"""Wallet service: balances, transfers, staking and history (PROTOCOL.md).

This is the read/build layer the CLI and miner use. It never holds a decrypted
key longer than one call: callers pass a :class:`~sccp.crypto.keys.Keypair` (or a
:class:`~sccp.crypto.pq.HybridKeypair`) and get a signed, canonical transaction
back. The scheme is carried by the key itself, so ``build_*`` needs no flag.

Everything is derived from a :class:`~sccp.chain.state.State`, so the same calls
work against the tip, a fork or a test fixture. History additionally needs a
chain, because the state alone keeps balances, not the transactions that produced
them.

A transfer needs two things from that state -- the spendable balance and the next
nonce -- so :meth:`WalletService.from_account_view` rebuilds them from one node's
``GET /v1/accounts/{address}`` answer. A wallet can then be used against a node
whose chain it has never synced.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from sccp.chain import dex
from sccp.chain.chain import Chain
from sccp.chain.state import Account, HtlcRecord, State, epoch_of
from sccp.chain.tx import MAX_SWAP_DEADLINE_BLOCKS, MAX_TOKEN_AMOUNT, sign_transaction, txid
from sccp.chess.rulesets import (
    canonical_opening_line,
    normalise_token_start_fen,
    ruleset_for,
)
from sccp.config import (
    DEFAULT_TIME_CONTROL_DELAY_MS,
    DEFAULT_TIME_CONTROL_INCREMENT_MS,
    DEFAULT_TIME_CONTROL_INITIAL_MS,
    NetworkParams,
    TimeControlPeriod,
    VariantParams,
    derive_token_asset_id,
    derive_variant_asset_id,
    format_coins,
    get_network,
    token_variant_name,
    units_per_coin,
)
from sccp.crypto.address import encode_address, validate_address
from sccp.crypto.pq import HybridKeypair
from sccp.errors import ConfigError, StateError, WalletServiceError
from sccp.protocol.models import TimeoutClaim, Transaction, TxType

DEFAULT_SOURCE = "the local chain in --data-dir"

SWAP_DEADLINE_BLOCKS = 20
"""Blocks a wallet sets a swap's expiry ahead of the height it signs at.

Twenty blocks is a few minutes on the testnet's block pacing: long enough for
inclusion and a retry, short enough that an order that sat in a mempool through
a stall is re-signed at a price the user saw rather than mined at a stale one.
"""
"""Where a wallet's state came from, when the caller does not say."""


def derive_address(keypair: HybridKeypair, params: NetworkParams) -> str:
    """The bech32 address of ``keypair`` on ``params``."""
    return encode_address(keypair.public_key_bytes, params)


@dataclass(frozen=True, slots=True)
class Balance:
    """A full picture of one account's funds."""

    address: str
    spendable: int
    immature: int
    bonded: int

    @property
    def total(self) -> int:
        """Everything the account owns."""
        return self.spendable + self.immature + self.bonded


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """One transaction that touched an address."""

    txid: str
    height: int
    type: TxType
    delta: int
    fee: int
    counterparty: str | None = None


class WalletService:
    """Balance, transfer and staking helpers over one ledger state."""

    def __init__(
        self,
        params: NetworkParams | str,
        state: State,
        *,
        chain: Chain | None = None,
        source: str = DEFAULT_SOURCE,
    ) -> None:
        self.params = get_network(params)
        self.state = state
        self.chain = chain
        self.source = source
        """Where the state came from, quoted in refusals so the user can check it."""

    @classmethod
    def from_account_view(
        cls,
        params: NetworkParams | str,
        document: Mapping[str, object],
        *,
        height: int = 0,
        source: str = "the node's account view",
    ) -> WalletService:
        """A wallet over one account exactly as a node reported it.

        A transfer needs a spendable balance and the next nonce, and both are in
        ``GET /v1/accounts/{address}``: the blocks that produced them are not
        consulted, so no chain database and no sync is needed. The document is
        validated against ``params``, which is what catches a ``--node`` that
        serves another network. The result has no chain, so :meth:`history` is
        not available on it.
        """
        network = get_network(params)
        reported = document.get("network")
        if not isinstance(reported, str):
            raise WalletServiceError("the node's account document names no network")
        if reported != network.network_id:
            raise WalletServiceError(
                f"the node serves {reported}, not {network.network_id}: pass --network "
                f"{reported} with a {reported} keyfile, or point --node at a "
                f"{network.network_id} node"
            )
        address = document.get("address")
        if not isinstance(address, str):
            raise WalletServiceError("the node's account document names no address")
        try:
            account = Account.from_dict(document)
        except StateError as exc:
            raise WalletServiceError(f"the node's account document is unreadable: {exc}") from exc
        return cls(
            network,
            State(network, height=height, accounts={address: account}),
            source=source,
        )

    # -- reads --------------------------------------------------------------

    @property
    def network(self) -> str:
        """The network id of this service."""
        return self.params.network_id

    def address_for(self, keypair: HybridKeypair) -> str:
        """The bech32 address of ``keypair`` on this network (0x00 or 0x01)."""
        return derive_address(keypair, self.params)

    def account(self, address: str) -> Account:
        """The account at ``address`` (a zeroed one if it never appeared)."""
        self._require_address(address)
        return self.state.account(address)

    def balance(self, address: str) -> Balance:
        """Spendable, immature and bonded balances for ``address``."""
        account = self.account(address)
        return Balance(
            address=address,
            spendable=account.balance,
            immature=account.immature,
            bonded=account.bonded,
        )

    def next_nonce(self, address: str) -> int:
        """The nonce the next transaction from ``address`` must use."""
        return self.account(address).nonce

    def required_fee(self, fee: int | None) -> int:
        """``fee`` if given and at least the network minimum, else the minimum."""
        if fee is None:
            return self.params.min_fee
        if fee < self.params.min_fee:
            raise WalletServiceError(
                f"fee {fee} base units is below the network minimum of "
                f"{self.params.min_fee} base units ({format_coins(self.params.min_fee)} coins)"
            )
        return fee

    def history(self, address: str) -> list[HistoryEntry]:
        """Every transaction in the adopted chain that touched ``address``."""
        if self.chain is None:
            raise WalletServiceError("history needs a chain, not just a state")
        self._require_address(address)
        entries: list[HistoryEntry] = []
        for stored in self.chain.main_chain():
            for tx in stored.block.transactions:
                entry = self._history_entry(tx, stored.height, address)
                if entry is not None:
                    entries.append(entry)
        return entries

    # -- helpers ------------------------------------------------------------

    def _resolve_nonce(self, sender: str, nonce: int | None) -> int:
        expected = self.next_nonce(sender)
        if nonce is None:
            return expected
        if nonce != expected:
            raise WalletServiceError(f"{sender} must use nonce {expected}, not {nonce}")
        return nonce

    def _epoch_of_next_block(self) -> int:
        """The epoch a transaction built now will be included in.

        Epoch windows are checked against the block a transaction lands in, not
        the tip it was built against, and the two differ in the last block of an
        epoch. A transaction built against the tip would be one epoch early
        exactly when it matters most (boundary blocks).
        """
        return epoch_of(self.state.height + 1, self.params)

    def _require_address(self, address: str) -> None:
        if not validate_address(address, self.params):
            raise WalletServiceError(f"{address!r} is not a valid {self.params.network_id} address")

    # -- transaction builders ----------------------------------------------

    def build_transfer(
        self,
        keypair: HybridKeypair,
        to: str,
        amount: int,
        *,
        fee: int | None = None,
        nonce: int | None = None,
        asset: str | None = None,
    ) -> Transaction:
        """Build and sign a transfer, raising if the sender cannot afford it.

        ``asset`` accepts an asset id, a variant name or its symbol. Omitting it
        (or naming ZQWX) transfers the native coin and keeps the protocol-v1
        payload byte-identical. A variant transfer still pays its fee in ZQWX.
        """
        sender = self.address_for(keypair)
        self._require_address(to)
        if amount <= 0:
            raise WalletServiceError("a transfer amount must be positive")
        if to == sender:
            raise WalletServiceError("a transfer must name a different recipient")
        resolved_asset = self._resolve_asset_name(asset) if asset is not None else None
        resolved_fee = self.required_fee(fee)
        if resolved_asset is not None:
            available = self.state.asset_balance(sender, resolved_asset)
            if available < amount:
                label = self._asset_label(resolved_asset)
                raise WalletServiceError(
                    f"{sender} has {available} {label}, the transfer needs {amount}"
                )
            if self.state.spendable(sender) < resolved_fee:
                raise WalletServiceError(
                    f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
                )
        else:
            total = amount + resolved_fee
            spendable = self.state.spendable(sender)
            if spendable < total:
                raise WalletServiceError(
                    f"{sender} has {format_coins(spendable)} spendable, the transfer needs "
                    f"{format_coins(total)} ({format_coins(amount)} plus a "
                    f"{format_coins(resolved_fee)} fee); this balance came from {self.source}"
                )
        payload: dict[str, object] = {
            "to": to,
            "amount": amount,
            "public_key": keypair.public_key_hex,
        }
        if resolved_asset is not None:
            payload["asset"] = resolved_asset
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.TRANSFER,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def _trade_asset(self, asset: str | None) -> str:
        """Resolve a pool side to an asset id; native ZQWX is the empty string."""
        resolved = self._resolve_asset_name(asset)
        return dex.NATIVE_ASSET if resolved is None else resolved

    def _require_trade_balance(
        self,
        address: str,
        asset: str,
        amount: int,
        fee: int,
        what: str,
    ) -> None:
        """Require ``amount`` of ``asset`` and the ZQWX fee for one pool side."""
        spendable = self.state.spendable(address)
        if spendable < fee:
            raise WalletServiceError(f"{address} cannot pay the {format_coins(fee)} ZQWX fee")
        if asset == dex.NATIVE_ASSET:
            if spendable < amount + fee:
                raise WalletServiceError(
                    f"{address} has {format_coins(spendable)} spendable, {what} needs "
                    f"{format_coins(amount)} plus a {format_coins(fee)} fee"
                )
            return
        available = self.state.asset_balance(address, asset)
        if available < amount:
            raise WalletServiceError(
                f"{address} has {available} units of {asset}, {what} needs {amount}"
            )

    def _require_pool_id(self, pool_id: str) -> None:
        """Check a pool id has the 32-byte lowercase hex form the payload needs."""
        if len(pool_id) != 64 or pool_id != pool_id.lower():
            raise WalletServiceError("a pool id must be 32-byte lowercase hex")
        try:
            bytes.fromhex(pool_id)
        except ValueError:
            raise WalletServiceError("a pool id must be hexadecimal") from None

    def build_create_pool(
        self,
        keypair: HybridKeypair,
        *,
        asset_a: str | None,
        amount_a: int,
        asset_b: str | None,
        amount_b: int,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a ``create_pool`` with an initial two-sided deposit.

        Omit a side (or name native ``ZQWX``) to pair the native coin with a
        variant asset. Amounts are base units. The chain orders the pair by
        asset id, and this builder does the same so the payload names the sides
        in the order the pool will store them.
        """
        sender = self.address_for(keypair)
        if amount_a <= 0 or amount_b <= 0:
            raise WalletServiceError("both initial pool amounts must be positive")
        resolved_a = self._trade_asset(asset_a)
        resolved_b = self._trade_asset(asset_b)
        if resolved_a == resolved_b:
            raise WalletServiceError("a pool needs two different assets")
        resolved_a, amount_a, resolved_b, amount_b = dex.normalize_pair(
            resolved_a, amount_a, resolved_b, amount_b
        )
        pool_id = dex.pool_id(resolved_a, resolved_b)
        if pool_id in self.state.pools:
            raise WalletServiceError(f"pool {pool_id} already exists")
        if not dex.locks_minimum_liquidity(amount_a, amount_b):
            raise WalletServiceError(
                "the initial deposit is too small: a pool locks its first "
                f"{dex.MINIMUM_LIQUIDITY} shares and this one would mint "
                f"{dex.initial_shares(amount_a, amount_b)}"
            )
        resolved_fee = self.required_fee(fee)
        self._require_trade_balance(sender, resolved_a, amount_a, resolved_fee, "the first side")
        self._require_trade_balance(sender, resolved_b, amount_b, resolved_fee, "the second side")
        payload: dict[str, object] = {
            "amount_a": amount_a,
            "amount_b": amount_b,
            "public_key": keypair.public_key_hex,
        }
        if resolved_a != dex.NATIVE_ASSET:
            payload["asset_a"] = resolved_a
        if resolved_b != dex.NATIVE_ASSET:
            payload["asset_b"] = resolved_b
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.CREATE_POOL,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def build_add_liquidity(
        self,
        keypair: HybridKeypair,
        *,
        pool_id: str,
        amount_a: int,
        amount_b: int,
        min_shares: int | None = None,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a proportional ``add_liquidity`` deposit.

        ``min_shares`` is the deposit's own floor on what it is worth, the same
        bound a swap puts on its output. Left unset it defaults to the shares the
        observed reserves promise *now*, so a pool whose price moved between this
        call and the block -- or, worse, a pool whose price was set by whoever
        created it -- cannot quietly mint fewer shares than the wallet quoted.
        Pass ``min_shares=0`` to opt out.
        """
        sender = self.address_for(keypair)
        self._require_pool_id(pool_id)
        if amount_a <= 0 or amount_b <= 0:
            raise WalletServiceError("both liquidity amounts must be positive")
        pool = self.state.pools.get(pool_id)
        resolved_fee = self.required_fee(fee)
        floor = 0
        if pool is None:
            if self.state.spendable(sender) < resolved_fee:
                raise WalletServiceError(
                    f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
                )
        else:
            shares = dex.added_shares(
                pool.reserve_a,
                pool.reserve_b,
                pool.total_shares,
                amount_a,
                amount_b,
            )
            if shares <= 0:
                raise WalletServiceError("the deposit is too small to mint a share")
            floor = shares if min_shares is None else min_shares
            if floor < 0:
                raise WalletServiceError("min_shares cannot be negative")
            if floor > shares:
                raise WalletServiceError(
                    f"the deposit mints {shares} shares at the pool's current ratio, "
                    f"below the requested minimum of {floor}"
                )
            self._require_trade_balance(sender, pool.asset_a, amount_a, resolved_fee, "the deposit")
            self._require_trade_balance(sender, pool.asset_b, amount_b, resolved_fee, "the deposit")
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.ADD_LIQUIDITY,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "pool_id": pool_id,
                "amount_a": amount_a,
                "amount_b": amount_b,
                "min_shares": floor,
                "public_key": keypair.public_key_hex,
            },
        )
        return sign_transaction(keypair, tx)

    def build_remove_liquidity(
        self,
        keypair: HybridKeypair,
        *,
        pool_id: str,
        shares: int,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a ``remove_liquidity`` redemption of pool shares."""
        sender = self.address_for(keypair)
        self._require_pool_id(pool_id)
        if shares <= 0:
            raise WalletServiceError("liquidity shares must be positive")
        pool = self.state.pools.get(pool_id)
        if pool is not None:
            owned = pool.shares.get(sender, 0)
            if shares > owned:
                raise WalletServiceError(
                    f"{sender} has {owned} pool shares, cannot remove {shares}"
                )
            amount_a, amount_b = dex.removed_amounts(
                pool.reserve_a, pool.reserve_b, pool.total_shares, shares
            )
            if amount_a <= 0 or amount_b <= 0:
                raise WalletServiceError("the redemption is too small to pay both sides")
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.REMOVE_LIQUIDITY,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "pool_id": pool_id,
                "shares": shares,
                "public_key": keypair.public_key_hex,
            },
        )
        return sign_transaction(keypair, tx)

    def build_swap(
        self,
        keypair: HybridKeypair,
        *,
        pool_id: str,
        asset_in: str | None,
        amount_in: int,
        min_amount_out: int,
        deadline_height: int | None = None,
        salt: str | None = None,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a constant-product ``swap`` with a signed minimum out.

        ``deadline_height`` is the order's expiry: the last block that may
        include it. Omitting it sets ``SWAP_DEADLINE_BLOCKS`` blocks past the
        wallet's view of the chain, which is long enough for a block or two of
        confirmation latency and short enough that a delayed order cannot be
        mined at a price its signer never saw.

        ``salt`` makes the swap the *reveal* half of a commit-reveal order
        (``PROTOCOL.md`` section 10.8): pass the same salt, and the same terms,
        that :meth:`build_swap_commit` was given. The node executes the swap only
        if a matching commitment is live and was mined in an earlier block, so a
        commitment is checkable rather than a promise. Without ``salt`` this is
        an ordinary public swap, which is what the browser wallet always signs.
        """
        sender = self.address_for(keypair)
        self._require_pool_id(pool_id)
        if amount_in <= 0:
            raise WalletServiceError("a swap input must be positive")
        if min_amount_out < 0:
            raise WalletServiceError("a swap minimum output cannot be negative")
        expiry = self._swap_deadline(deadline_height)
        resolved_in = self._trade_asset(asset_in)
        pool = self.state.pools.get(pool_id)
        if pool is not None:
            if resolved_in not in (pool.asset_a, pool.asset_b):
                raise WalletServiceError(f"pool {pool_id} does not trade asset {resolved_in!r}")
            native_in = resolved_in == pool.asset_a
            reserve_in = pool.reserve_a if native_in else pool.reserve_b
            reserve_out = pool.reserve_b if native_in else pool.reserve_a
            amount_out = dex.swap_output(
                reserve_in, reserve_out, amount_in, self.params.dex_fee_bps
            )
            if amount_out < min_amount_out:
                raise WalletServiceError(
                    f"the swap pays {amount_out}, below the requested minimum {min_amount_out}"
                )
            self._require_trade_balance(sender, resolved_in, amount_in, 0, "the swap input")
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
            )
        payload: dict[str, object] = {
            "pool_id": pool_id,
            "amount_in": amount_in,
            "min_amount_out": min_amount_out,
            "deadline_height": expiry,
            "public_key": keypair.public_key_hex,
        }
        if resolved_in != dex.NATIVE_ASSET:
            payload["asset_in"] = resolved_in
        if salt is not None:
            payload["salt"] = self._swap_salt(salt)
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.SWAP,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def build_swap_commit(
        self,
        keypair: HybridKeypair,
        *,
        pool_id: str,
        asset_in: str | None,
        amount_in: int,
        min_amount_out: int,
        deadline_height: int | None = None,
        salt: str,
        expires_at_height: int | None = None,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a ``swap_commit`` for the order the arguments name.

        The transaction carries only the order's digest and the height at which
        the salt stops working, so a mempool observer learns neither the pool nor
        the size nor the floor before the reveal is mined. The salt stays with
        the caller: it is what makes the later :meth:`build_swap` valid, and
        losing it costs the commitment's fee and nothing else -- a commit escrows
        no funds.

        ``expires_at_height`` defaults to the order's own deadline, because a
        commitment that outlives the order it hides buys nothing. A caller that
        wants a grace period can pass a later height, up to
        ``MAX_SWAP_DEADLINE_BLOCKS`` past the chain's tip.
        """
        sender = self.address_for(keypair)
        self._require_pool_id(pool_id)
        if amount_in <= 0:
            raise WalletServiceError("a swap input must be positive")
        if min_amount_out < 0:
            raise WalletServiceError("a swap minimum output cannot be negative")
        deadline = self._swap_deadline(deadline_height)
        expires = deadline if expires_at_height is None else expires_at_height
        if expires <= self.state.height:
            raise WalletServiceError(
                f"a commitment expiring at {expires} is not after height {self.state.height}"
            )
        if expires > self.state.height + MAX_SWAP_DEADLINE_BLOCKS:
            raise WalletServiceError(
                f"a commitment more than {MAX_SWAP_DEADLINE_BLOCKS} blocks past height "
                f"{self.state.height} would outlive any order it could hide"
            )
        commitment = dex.swap_commitment(
            sender=sender,
            pool_id=pool_id,
            asset_in=self._trade_asset(asset_in),
            amount_in=amount_in,
            min_amount_out=min_amount_out,
            deadline_height=deadline,
            salt=self._swap_salt(salt),
        )
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.SWAP_COMMIT,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "commitment": commitment,
                "expires_at_height": expires,
                "public_key": keypair.public_key_hex,
            },
        )
        return sign_transaction(keypair, tx)

    def _swap_deadline(self, deadline_height: int | None) -> int:
        """Resolve the expiry both swap builders and the chain must agree on."""
        expiry = (
            self.state.height + SWAP_DEADLINE_BLOCKS if deadline_height is None else deadline_height
        )
        if expiry < self.state.height:
            raise WalletServiceError(
                f"a swap deadline of {expiry} has already passed at height {self.state.height}"
            )
        if expiry > self.state.height + MAX_SWAP_DEADLINE_BLOCKS:
            raise WalletServiceError(
                f"a swap deadline more than {MAX_SWAP_DEADLINE_BLOCKS} blocks past height "
                f"{self.state.height} cannot be mined"
            )
        return expiry

    def _swap_salt(self, salt: str) -> str:
        """Require a 32-byte hex salt: one spelling, shared by both halves."""
        if len(salt) != 64 or salt != salt.lower() or salt.strip("0123456789abcdef"):
            raise WalletServiceError("a swap salt must be a 32-byte lowercase hex string")
        return salt

    def _resolve_asset_name(self, asset: str | None) -> str | None:
        """Resolve an asset id, variant name or symbol to an id (native is None).

        Built-in variants and chain-registered tokens both resolve. A literal
        64-hex id is accepted as well, which is what a wallet built from a
        node's account view needs: that view names balances by asset id but does
        not carry the chain's token registry.
        """
        if asset is None or asset == "ZQWX":
            return None
        variants = tuple(self.state.variant_params().values())
        for variant in variants:
            if asset in (variant.asset, variant.name):
                return variant.asset
        symbols = [variant.asset for variant in variants if variant.symbol == asset]
        if len(symbols) == 1:
            return symbols[0]
        if len(symbols) > 1:
            raise WalletServiceError(
                f"asset symbol {asset!r} is ambiguous; use a variant name or asset id"
            )
        if len(asset) == 64 and all(character in "0123456789abcdef" for character in asset):
            return asset
        raise WalletServiceError(f"unknown asset {asset!r}")

    def _asset_label(self, asset: str) -> str:
        """A token's symbol when this state knows it, else a shortened asset id."""
        try:
            return self.state.variant_for_asset(asset).symbol
        except ConfigError:
            return f"{asset[:8]}…"

    def build_htlc_lock(
        self,
        keypair: HybridKeypair,
        *,
        hashlock: str,
        timelock_height: int,
        beneficiary: str,
        amount: int,
        fee: int | None = None,
        nonce: int | None = None,
        asset: str | None = None,
    ) -> Transaction:
        """Build and sign an ``htlc_lock`` transaction.

        ``hashlock`` is the SHA-256 of a 32-byte preimage, the same bytes the
        Ethereum contract checks. ``timelock_height`` is an absolute SCCP height;
        the transaction is invalid once the chain reaches it.
        """
        sender = self.address_for(keypair)
        self._require_address(beneficiary)
        if amount <= 0:
            raise WalletServiceError("an htlc amount must be positive")
        if len(hashlock) != 64 or hashlock != hashlock.lower():
            raise WalletServiceError("an htlc hashlock must be 32-byte lowercase hex")
        try:
            bytes.fromhex(hashlock)
        except ValueError:
            raise WalletServiceError("an htlc hashlock must be hexadecimal") from None
        if timelock_height <= self.state.height:
            raise WalletServiceError(
                f"the timelock {timelock_height} is not after the wallet's height "
                f"{self.state.height}"
            )
        selected = self._resolve_asset_name(asset)
        resolved_fee = self.required_fee(fee)
        if selected is None:
            if self.state.spendable(sender) < amount + resolved_fee:
                raise WalletServiceError(f"{sender} cannot lock {amount} plus a {resolved_fee} fee")
        else:
            if self.state.asset_balance(sender, selected) < amount:
                raise WalletServiceError(f"{sender} does not hold {amount} of {selected}")
            if self.state.spendable(sender) < resolved_fee:
                raise WalletServiceError(f"{sender} cannot pay the {resolved_fee} ZQWX fee")
        payload: dict[str, object] = {
            "public_key": keypair.public_key_hex,
            "hashlock": hashlock,
            "timelock_height": timelock_height,
            "beneficiary": beneficiary,
            "amount": amount,
        }
        if selected is not None:
            payload["asset"] = selected
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.HTLC_LOCK,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def _htlc_for(self, htlc_id: str) -> HtlcRecord:
        record = self.state.htlcs.get(htlc_id)
        if record is None:
            raise WalletServiceError(f"unknown htlc {htlc_id!r}")
        return record

    def build_htlc_claim(
        self,
        keypair: HybridKeypair,
        *,
        htlc_id: str,
        preimage: str,
        fee: int | None = None,
        nonce: int | None = None,
        record: HtlcRecord | None = None,
    ) -> Transaction:
        """Build and sign an ``htlc_claim`` that reveals ``preimage``.

        ``record`` lets a caller that read the lock from a node (which does not
        carry consensus state in an account view) supply the terms it is
        claiming. Without it the record is read from local state.
        """
        sender = self.address_for(keypair)
        stored = record if record is not None else self._htlc_for(htlc_id)
        if stored.htlc_id != htlc_id:
            raise WalletServiceError("the htlc record names a different lock")
        if sender != stored.beneficiary:
            raise WalletServiceError(f"the htlc pays {stored.beneficiary}, not {sender}")
        if len(preimage) != 64 or preimage != preimage.lower():
            raise WalletServiceError("an htlc preimage must be 32-byte lowercase hex")
        try:
            preimage_bytes = bytes.fromhex(preimage)
        except ValueError:
            raise WalletServiceError("an htlc preimage must be hexadecimal") from None
        if hashlib.sha256(preimage_bytes).hexdigest() != stored.hashlock:
            raise WalletServiceError("the preimage does not open this htlc")
        resolved_fee = self.required_fee(fee)
        spendable = self.state.spendable(sender)
        if stored.asset:
            if spendable < resolved_fee:
                raise WalletServiceError(f"{sender} cannot pay the {resolved_fee} ZQWX fee")
        elif spendable + stored.amount < resolved_fee:
            raise WalletServiceError("the htlc amount cannot cover the network fee")
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.HTLC_CLAIM,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "public_key": keypair.public_key_hex,
                "htlc_id": htlc_id,
                "preimage": preimage,
            },
        )
        return sign_transaction(keypair, tx)

    def build_htlc_refund(
        self,
        keypair: HybridKeypair,
        *,
        htlc_id: str,
        fee: int | None = None,
        nonce: int | None = None,
        record: HtlcRecord | None = None,
    ) -> Transaction:
        """Build and sign an ``htlc_refund``; valid only at/after the timelock.

        ``record`` is the same node-view escape hatch as :meth:`build_htlc_claim`.
        """
        sender = self.address_for(keypair)
        stored = record if record is not None else self._htlc_for(htlc_id)
        if stored.htlc_id != htlc_id:
            raise WalletServiceError("the htlc record names a different lock")
        if sender != stored.sender:
            raise WalletServiceError(f"only {stored.sender} may refund this htlc")
        resolved_fee = self.required_fee(fee)
        spendable = self.state.spendable(sender)
        if stored.asset:
            if spendable < resolved_fee:
                raise WalletServiceError(f"{sender} cannot pay the {resolved_fee} ZQWX fee")
        elif spendable + stored.amount < resolved_fee:
            raise WalletServiceError("the htlc amount cannot cover the network fee")
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.HTLC_REFUND,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={"public_key": keypair.public_key_hex, "htlc_id": htlc_id},
        )
        return sign_transaction(keypair, tx)

    def build_register(
        self,
        keypair: HybridKeypair,
        *,
        engine: str,
        bond: int | None = None,
        fee: int | None = None,
        nonce: int | None = None,
        variant: str = "standard",
    ) -> Transaction:
        """Build and sign a miner registration locking ``bond``.

        ``variant`` names the rules this miner plays. Standard is the default
        and is omitted from the payload, so a standard registration has exactly
        the protocol-v1 transaction id.
        """
        sender = self.address_for(keypair)
        try:
            selected = self.state.variant(variant)
        except ConfigError as exc:
            raise WalletServiceError(str(exc)) from None
        resolved_bond = self.params.min_bond if bond is None else bond
        if resolved_bond < self.params.min_bond:
            raise WalletServiceError(
                f"bond {resolved_bond} is below the minimum {self.params.min_bond}"
            )
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_bond + resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot cover a {format_coins(resolved_bond)} bond plus a "
                f"{format_coins(resolved_fee)} fee"
            )
        payload: dict[str, object] = {
            "public_key": keypair.public_key_hex,
            "engine": engine,
            "bond": resolved_bond,
        }
        if selected.name != "standard":
            payload["variant"] = selected.name
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.REGISTER,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def build_update_registration(
        self,
        keypair: HybridKeypair,
        *,
        extend_epochs: int | None = None,
        bond: int | None = None,
        engine: str | None = None,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign an ``update_registration`` for a miner already on chain.

        Registration is a lease of ``registration_epochs`` epochs rather than a
        permanent seat, and this is the transaction that moves the lease without
        paying the bond again. The state machine has always applied it (the
        ``extend_epochs``, ``bond`` and ``engine`` fields), but nothing could
        build one, so the only renewal path was a second ``register`` and a
        second bond -- and a fleet that did neither fell off every roster in the
        same epoch. That is what the testnet did at epoch 25: no roster, no
        finality, and no pairing either, because its clock witnesses had lapsed
        on the same schedule.
        """
        sender = self.address_for(keypair)
        account = self.state.account(sender)
        if account.registered_until_epoch is None:
            raise WalletServiceError(
                f"{sender} is not registered on {self.params.network_id}; register before renewing"
            )
        payload: dict[str, object] = {"public_key": keypair.public_key_hex}
        if extend_epochs is not None:
            if extend_epochs <= 0:
                raise WalletServiceError("extend_epochs must be positive")
            payload["extend_epochs"] = extend_epochs
        if bond is not None:
            if bond <= 0:
                raise WalletServiceError(f"a bond top-up must be positive, got {bond}")
            payload["bond"] = bond
        if engine is not None:
            payload["engine"] = engine
        if len(payload) == 1:
            # ``public_key`` alone is the signature envelope, not a change, and
            # the transaction layer refuses the transaction: say so here, where
            # the answer can name the flags.
            raise WalletServiceError("an update_registration needs extend_epochs, bond or engine")
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < (bond or 0) + resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot cover a {format_coins((bond or 0) + resolved_fee)} update"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.UPDATE_REGISTRATION,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def build_register_token(  # noqa: C901  complexity 27
        self,
        keypair: HybridKeypair,
        *,
        subsidy: int,
        ticket: str | None = None,
        name: str | None = None,
        ruleset: str | None = None,
        symbol: str | None = None,
        display_name: str | None = None,
        initial_supply: int = 0,
        decimals: int = 8,
        halving_interval: int | None = None,
        max_supply: int | None = None,
        min_plies: int | None = None,
        start_fen: str | None = None,
        opening_book: str | None = None,
        openings: Sequence[str | Sequence[str]] = (),
        time_control_initial_ms: int = DEFAULT_TIME_CONTROL_INITIAL_MS,
        time_control_increment_ms: int = DEFAULT_TIME_CONTROL_INCREMENT_MS,
        time_control_delay_ms: int = DEFAULT_TIME_CONTROL_DELAY_MS,
        time_control_first_moves: int | None = None,
        time_control_periods: Sequence[TimeControlPeriod | Mapping[str, object]] = (),
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a permissionless ``register_token`` transaction.

        A new token is identified by a unique ``ticket`` and the ruleset that
        settles its games. A ticket is 16 lowercase hex characters (recommended)
        or a short four-digit registration serial. It derives the internal
        variant name ``token-<ticket>`` and salts the token id; ``display_name``
        and ``symbol`` are the user's chosen name and ticker. Neither is
        identity, so another registration may reuse them and only the token id
        (the network-assigned asset id) distinguishes the two. The legacy
        ``name``/``symbol``/``display_name`` form is kept for pre-ticket chains.

        ``start_fen`` pins the position every game of this token starts from. It
        is canonicalised here and replayed against the chosen ruleset, so a
        middle-game or variant position becomes part of the token's immutable
        definition; a FEN-only token defaults to ``opening_book="none"``.

        ``openings`` is an optional per-token book: SAN lines (or space-delimited
        SAN strings) replayed against ``ruleset`` here and stored canonically on
        chain. A line may carry up to 40 plies (20 full moves), so it can certify
        a middle-game prefix. ``time_control_periods`` adds FIDE-style later
        periods, each with its own delay or increment.

        The local state is checked for a duplicate ticket, internal variant or
        asset id, so an impossible combination fails here instead of after paying
        a fee; the chain repeats every check.
        """
        sender = self.address_for(keypair)
        if ticket is not None:
            if name is not None:
                raise WalletServiceError(
                    "a ticketed token derives its internal variant name from the ticket"
                )
            if symbol is None or display_name is None:
                raise WalletServiceError("a ticketed token needs a display name and a ticker")
            try:
                name = token_variant_name(ticket)
            except ConfigError as exc:
                raise WalletServiceError(str(exc)) from None
        elif name is None or symbol is None or display_name is None:
            raise WalletServiceError("a token registration needs a ticket or a full name")
        if ruleset is None:
            raise WalletServiceError("a token registration must name its ruleset")
        resolved_min_plies = self.params.min_plies if min_plies is None else min_plies
        if opening_book is not None:
            resolved_opening_book = opening_book
        elif ticket is not None and openings:
            resolved_opening_book = f"token-{ticket}"
        elif start_fen is not None:
            resolved_opening_book = "none"
        else:
            resolved_opening_book = self.params.book_version
        if initial_supply < 0:
            raise WalletServiceError("initial_supply cannot be negative")
        for label, value in (
            ("initial_supply", initial_supply),
            ("subsidy", subsidy),
            ("max_supply", max_supply),
        ):
            if value is not None and value > MAX_TOKEN_AMOUNT:
                raise WalletServiceError(f"{label} exceeds the {MAX_TOKEN_AMOUNT}-unit ceiling")
        if resolved_min_plies > self.params.max_plies:
            raise WalletServiceError(
                f"min_plies {resolved_min_plies} exceeds the network's max_plies "
                f"{self.params.max_plies}"
            )
        if (
            initial_supply
            and max_supply is not None
            and initial_supply > max_supply * units_per_coin(decimals)
        ):
            raise WalletServiceError(
                f"initial_supply {initial_supply} exceeds the {max_supply}-coin supply cap"
            )
        if ticket is not None and ticket in self.state.token_tickets():
            raise WalletServiceError(f"ticket {ticket} is already registered")
        if name in self.state.variant_names():
            raise WalletServiceError(
                f"variant {name!r} is already known; a token's variant name must be new"
            )
        try:
            selected_ruleset = ruleset_for(ruleset)
            canonical_start = (
                normalise_token_start_fen(selected_ruleset, start_fen)
                if start_fen is not None
                else None
            )
            canonical_openings = tuple(
                canonical_opening_line(
                    selected_ruleset.name,
                    line.split() if isinstance(line, str) else list(line),
                    start_fen=canonical_start,
                )
                for line in openings
            )
            canonical_periods = tuple(
                period
                if isinstance(period, TimeControlPeriod)
                else TimeControlPeriod.model_validate(period)
                for period in time_control_periods
            )
            token = VariantParams(
                name=name,
                ticket=ticket,
                rules=selected_ruleset.pgn_rules,
                ruleset=ruleset,
                start_fen=canonical_start,
                asset=(
                    derive_token_asset_id(ticket, decimals, ruleset)
                    if ticket is not None
                    else derive_variant_asset_id(name, symbol, decimals, ruleset)
                ),
                symbol=symbol,
                display_name=display_name,
                decimals=decimals,
                subsidy=subsidy,
                halving_interval=halving_interval,
                max_supply=max_supply,
                min_plies=resolved_min_plies,
                opening_book=resolved_opening_book,
                time_control_initial_ms=time_control_initial_ms,
                time_control_increment_ms=time_control_increment_ms,
                time_control_delay_ms=time_control_delay_ms,
                time_control_first_moves=time_control_first_moves,
                time_control_periods=canonical_periods,
                openings=canonical_openings,
            )
        except (ValueError, ConfigError) as exc:
            raise WalletServiceError(f"invalid token parameters: {exc}") from None
        assert token.asset is not None
        known_variants = self.state.variant_params().values()
        if any(candidate.asset == token.asset for candidate in known_variants):
            raise WalletServiceError(f"asset id {token.asset} is already registered")
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot pay the {format_coins(resolved_fee)} ZQWX fee"
            )
        payload: dict[str, object] = {
            "ruleset": ruleset,
            "decimals": decimals,
            "initial_supply": initial_supply,
            "subsidy": subsidy,
            "min_plies": resolved_min_plies,
            "opening_book": resolved_opening_book,
            "time_control_initial_ms": time_control_initial_ms,
            "time_control_increment_ms": time_control_increment_ms,
            "time_control_delay_ms": time_control_delay_ms,
            "public_key": keypair.public_key_hex,
        }
        if ticket is not None:
            payload["ticket"] = ticket
            payload["symbol"] = symbol
            payload["display_name"] = display_name
        else:
            payload["variant"] = name
            payload["symbol"] = symbol
            payload["display_name"] = display_name
        if canonical_start is not None:
            payload["start_fen"] = canonical_start
        if canonical_openings:
            payload["openings"] = [list(line) for line in canonical_openings]
        if time_control_first_moves is not None:
            payload["time_control_first_moves"] = time_control_first_moves
        if canonical_periods:
            payload["time_control_periods"] = [
                period.model_dump(mode="json") for period in canonical_periods
            ]
        if halving_interval is not None:
            payload["halving_interval"] = halving_interval
        if max_supply is not None:
            payload["max_supply"] = max_supply
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.REGISTER_TOKEN,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload=payload,
        )
        return sign_transaction(keypair, tx)

    def build_register_witness(
        self,
        keypair: HybridKeypair,
        *,
        bond: int | None = None,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a ``register_witness`` locking a clock-witness bond.

        The chain stores the sender's hybrid public key beside the bond, so a
        later claim can verify receipt and checkpoint signatures against the
        witness registry instead of trusting whoever presents them.

        A seat lasts ``registration_epochs``, so registering the same key again
        is a *renewal*: the chain carries the bond the seat already holds and
        charges only an increase, which is why ``bond`` defaults to the larger
        of the network's ``clock_witness_bond`` and the seat's current bond. An
        address with no seat registers normally and locks the whole bond.
        """
        sender = self.address_for(keypair)
        existing = self.state.witnesses.get(sender)
        carried = existing.bond if existing is not None else 0
        resolved_bond = max(self.params.clock_witness_bond, carried) if bond is None else bond
        if resolved_bond < self.params.clock_witness_bond:
            raise WalletServiceError(
                f"witness bond {resolved_bond} is below the minimum "
                f"{self.params.clock_witness_bond}"
            )
        if resolved_bond < carried:
            raise WalletServiceError(
                f"the seat on {sender} already holds a {format_coins(carried)} bond; "
                f"a renewal cannot lower it to {format_coins(resolved_bond)}"
            )
        resolved_fee = self.required_fee(fee)
        locked = resolved_bond - carried
        if self.state.spendable(sender) < locked + resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot cover a {format_coins(locked)} witness bond plus a "
                f"{format_coins(resolved_fee)} fee"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.REGISTER_WITNESS,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "public_key": keypair.public_key_hex,
                "bond": resolved_bond,
            },
        )
        return sign_transaction(keypair, tx)

    def build_unregister_witness(
        self,
        keypair: HybridKeypair,
        *,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign an ``unregister_witness`` releasing a witness bond.

        A clock-witness seat locks ``clock_witness_bond`` and nothing hands it
        back on its own: the miner's ``unregister`` needs a registration lease,
        which a witness-only account never has. This starts ``unbond_delay``; the
        bond itself moves back to spendable with a later ``withdraw_bond``, so
        evidence against the seat can still land in between.

        A key that also mines is refused: the whole bonded pot belongs to that
        lease, and ``unregister`` -- not this -- is what ends it.
        """
        sender = self.address_for(keypair)
        account = self.account(sender)
        if account.registered_until_epoch is not None:
            raise WalletServiceError(
                f"{sender} also holds a miner registration on {self.params.network_id}; "
                "run the miner unregister instead, which releases the whole bond"
            )
        if account.unbonding_height is not None:
            raise WalletServiceError(
                f"{sender} is already unbonding since height {account.unbonding_height}"
            )
        witness = self.state.witnesses.get(sender)
        if witness is None and account.bonded == 0:
            raise WalletServiceError(
                f"{sender} holds no clock-witness seat and no witness bond to release"
            )
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(f"{sender} cannot cover the {format_coins(resolved_fee)} fee")
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.UNREGISTER_WITNESS,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={"public_key": keypair.public_key_hex},
        )
        return sign_transaction(keypair, tx)

    def build_withdraw_bond(
        self,
        keypair: HybridKeypair,
        *,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign the ``withdraw_bond`` that ends an unbonding.

        This is the second half of ``unregister_witness`` (and of the miner's
        ``unregister``): the bond sits in ``bonded`` until ``unbond_delay`` has
        elapsed, and this moves the whole pot back to spendable and drops the
        witness record with it.
        """
        sender = self.address_for(keypair)
        account = self.account(sender)
        if account.unbonding_height is None:
            raise WalletServiceError(f"{sender} has not started unbonding")
        if self.state.height + 1 < account.unbonding_height:
            raise WalletServiceError(
                f"the bond on {sender} is locked until height {account.unbonding_height}; "
                f"the next block is {self.state.height + 1}"
            )
        if account.bonded == 0:
            raise WalletServiceError(f"{sender} has no bond left to withdraw")
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < resolved_fee:
            raise WalletServiceError(f"{sender} cannot cover the {format_coins(resolved_fee)} fee")
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.WITHDRAW_BOND,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={"public_key": keypair.public_key_hex},
        )
        return sign_transaction(keypair, tx)

    def build_availability(
        self,
        keypair: HybridKeypair,
        *,
        nonce_secret: str,
        max_games: int = 1,
        epoch: int | None = None,
        fee: int | None = None,
        tx_nonce: int | None = None,
    ) -> Transaction:
        """Build an availability commitment for the epoch two ahead."""
        from sccp.protocol.beacon import commitment

        sender = self.address_for(keypair)
        target = self._epoch_of_next_block() + self.params.availability_lead
        if epoch is not None and epoch != target:
            raise WalletServiceError(
                f"availability must be committed for epoch {target}, not {epoch}"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.AVAILABILITY,
            sender=sender,
            nonce=self._resolve_nonce(sender, tx_nonce),
            fee=self.required_fee(fee),
            payload={
                "public_key": keypair.public_key_hex,
                "epoch": target,
                "max_games": max_games,
                "commitment": commitment(sender, target, nonce_secret),
            },
        )
        return sign_transaction(keypair, tx)

    def build_reveal(
        self,
        keypair: HybridKeypair,
        nonce_secret: str,
        *,
        epoch: int | None = None,
        fee: int | None = None,
        tx_nonce: int | None = None,
    ) -> Transaction:
        """Build and sign the reveal matching an availability commitment."""
        sender = self.address_for(keypair)
        target = self._epoch_of_next_block() + 1 if epoch is None else epoch
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.REVEAL,
            sender=sender,
            nonce=self._resolve_nonce(sender, tx_nonce),
            fee=self.required_fee(fee),
            payload={
                "public_key": keypair.public_key_hex,
                "epoch": target,
                "nonce": nonce_secret,
            },
        )
        return sign_transaction(keypair, tx)

    def build_timeout_claim(
        self,
        keypair: HybridKeypair,
        claim: TimeoutClaim,
        *,
        fee: int | None = None,
        nonce: int | None = None,
    ) -> Transaction:
        """Build and sign a bonded ``timeout_claim`` transaction.

        ``claim`` is the locally verified evidence bundle a miner assembles from
        witness receipts. The transaction layer re-verifies it against chain
        state, so this builder only checks identity, network and funds: the
        bond and fee must be spendable when the claim is built.
        """
        sender = self.address_for(keypair)
        if claim.network != self.network or claim.certificate.network != self.network:
            raise WalletServiceError(
                f"the timeout claim is for {claim.network!r}, this wallet is for {self.network!r}"
            )
        if claim.certificate.match_id != claim.match_id:
            raise WalletServiceError("the timeout claim does not match its certificate")
        if claim.last_move.network != self.network or claim.last_move.match_id != claim.match_id:
            raise WalletServiceError(
                "the timeout claim's last move is for another match or network"
            )
        if claim.last_move.seat != sender:
            raise WalletServiceError(
                f"the timeout claim must be signed by its claimant "
                f"{claim.last_move.seat}, not {sender}"
            )
        if claim.bond < self.params.min_timeout_bond:
            raise WalletServiceError(
                f"a timeout claim bond must be at least {self.params.min_timeout_bond}, "
                f"not {claim.bond}"
            )
        resolved_fee = self.required_fee(fee)
        if self.state.spendable(sender) < claim.bond + resolved_fee:
            raise WalletServiceError(
                f"{sender} cannot cover a {format_coins(claim.bond)} timeout bond plus a "
                f"{format_coins(resolved_fee)} fee; this balance came from {self.source}"
            )
        tx = Transaction(
            network=self.params.network_id,
            type=TxType.TIMEOUT_CLAIM,
            sender=sender,
            nonce=self._resolve_nonce(sender, nonce),
            fee=resolved_fee,
            payload={
                "match_id": claim.match_id,
                "certificate": claim.certificate.model_dump(mode="json", by_alias=True),
                "last_move": claim.last_move.model_dump(mode="json", by_alias=True),
                "clock_evidence": claim.clock_evidence.model_dump(mode="json", by_alias=True),
                "bond": claim.bond,
                "public_key": keypair.public_key_hex,
            },
        )
        return sign_transaction(keypair, tx)

    def _history_entry(self, tx: Transaction, height: int, address: str) -> HistoryEntry | None:
        if tx.sender == address:
            if tx.type is TxType.TRANSFER:
                amount = tx.payload.get("amount")
                delta = -(amount if isinstance(amount, int) else 0) - tx.fee
                to = tx.payload.get("to")
                return HistoryEntry(
                    txid=txid(tx),
                    height=height,
                    type=tx.type,
                    delta=delta,
                    fee=tx.fee,
                    counterparty=to if isinstance(to, str) else None,
                )
            return HistoryEntry(
                txid=txid(tx), height=height, type=tx.type, delta=-tx.fee, fee=tx.fee
            )
        if tx.type is TxType.TRANSFER and tx.payload.get("to") == address:
            amount = tx.payload.get("amount")
            return HistoryEntry(
                txid=txid(tx),
                height=height,
                type=tx.type,
                delta=amount if isinstance(amount, int) else 0,
                fee=0,
                counterparty=tx.sender,
            )
        return None


__all__ = ["Balance", "HistoryEntry", "WalletService", "derive_address"]
