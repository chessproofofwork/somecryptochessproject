"""The genesis document's refusal paths (PROTOCOL.md sections 12-13; audit T-01).

A genesis document is the most consequential input the chain parses: its hash is
a network's identity, so every field in it is either checked or it is a way to
put something into consensus that no rule ever reviewed. The happy paths live in
``test_chain_genesis.py``; this module is the other half -- one case per shape the
parser must reject, and per ledger effect the applier must refuse.

Two levels are covered, because they are reachable differently. ``parse_genesis_*``
is what a node reads off disk, so a malformed *document* must be an error before a
single account is created. ``build_genesis`` is the programmatic path the
deployment helpers and the tests use, so the same invariants are asserted on the
frozen dataclasses: a caller that skips the JSON layer must not be able to commit
a pool or an HTLC the document layer would have refused.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from sccp.chain import genesis
from sccp.chain.block import block_hash
from sccp.chain.genesis import (
    GenesisAllocation,
    GenesisHtlc,
    GenesisPool,
    build_genesis,
    genesis_document,
    load_genesis,
    parse_genesis_document,
    zero_address,
)
from sccp.chain.genesis import (
    testnet_demo_keypair as demo_keypair,
)
from sccp.chain.state import HtlcStatus, State, TokenRecord
from sccp.config import C960_ASSET_ID, C960_VARIANT, TESTNET, UNITS_PER_COIN, c960_token
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import GenesisError
from sccp.protocol.models import Block

COINS = UNITS_PER_COIN
UNPINNED = TESTNET.model_copy(update={"genesis_hash": None})
"""Testnet without the pinned hash: a mutated document has a different hash."""


def _allocation(
    amount: int = 1_000 * COINS, *, asset: str = "", index: int = 0
) -> GenesisAllocation:
    """A valid allocation, keyed by ``index`` so two of them are two addresses."""
    keypair: HybridKeypair = hybrid_keypair_from_seed(bytes([0x30 + index]) * 32)
    return GenesisAllocation(
        address=encode_address(keypair.public_key_bytes, UNPINNED),
        public_key=keypair.public_key_hex,
        amount=amount,
        asset=asset,
    )


def _token() -> TokenRecord:
    """The shipped custom token: a registration with no premint."""
    return TokenRecord(
        name=C960_VARIANT,
        variant=c960_token(),
        owner=zero_address(UNPINNED),
        registered_at_height=0,
    )


def _base_document() -> dict[str, object]:
    """A document that parses: every section present, every cross-check satisfied.

    The pool creator holds both sides of the pair -- one address, two assets --
    because a genesis pool is debited from its creator exactly as a later deposit
    would be.
    """
    creator = _allocation(21 * COINS)
    creator_variant = _allocation(10 * COINS, asset=C960_ASSET_ID)
    beneficiary = _allocation(COINS, index=1)
    pool = GenesisPool(
        creator=creator.address,
        asset_a="",
        amount_a=10 * COINS,
        asset_b=C960_ASSET_ID,
        amount_b=5 * COINS,
    )
    htlc = GenesisHtlc(
        sender=creator.address,
        beneficiary=beneficiary.address,
        hashlock=genesis.testnet_bridge_hashlock(),
        amount=COINS,
        timelock_height=100,
        status=HtlcStatus.CLAIMED,
        preimage=genesis.testnet_bridge_preimage(),
        closed_at_height=0,
        nonce=9,
    )
    return genesis_document(
        UNPINNED,
        timestamp=1_700_000_000,
        allocations=(creator, creator_variant, beneficiary),
        pools=(pool,),
        htlcs=(htlc,),
        tokens=(_token(),),
    )


def _entry(document: dict[str, object], key: str, index: int = 0) -> dict[str, object]:
    """The ``index``-th object of a document section, as a mapping a case can edit."""
    section = document[key]
    assert isinstance(section, list), f"{key} is a list in the base document"
    entry = cast("list[object]", section)[index]
    assert isinstance(entry, dict), f"{key}[{index}] is an object in the base document"
    return cast("dict[str, object]", entry)


def _variant_of_token(document: dict[str, object]) -> dict[str, object]:
    """The embedded ``variant`` record of the first genesis token."""
    variant = _entry(document, "tokens")["variant"]
    assert isinstance(variant, dict)
    return cast("dict[str, object]", variant)


def _drop(document: dict[str, object], key: str) -> None:
    """Remove one field from the first genesis token's variant record."""
    _variant_of_token(document).pop(key, None)


def _replace(document: dict[str, object], key: str, index: int, value: object) -> None:
    """Overwrite one entry of a document section with something that is not an object."""
    section = cast("list[object]", document[key])
    section[index] = value


def test_the_base_document_parses() -> None:
    """Every refusal below is one edit away from a document that *does* parse."""
    block, state = parse_genesis_document(UNPINNED, _base_document())
    assert block.header.height == 0
    assert len(state.pools) == 1
    assert len(state.htlcs) == 1


ALLOCATION_CASES: list[tuple[str, Callable[[dict[str, object]], None]]] = [
    ("not-a-list", lambda document: document.update(allocations={})),
    ("item-not-an-object", lambda document: _replace(document, "allocations", 0, 7)),
    ("unknown-field", lambda document: _entry(document, "allocations").update(vesting=1)),
    (
        "address-not-this-network",
        lambda document: _entry(document, "allocations").update(address="sccpt1nope"),
    ),
    (
        "public-key-missing",
        lambda document: _entry(document, "allocations").update(public_key=None),
    ),
    (
        "public-key-not-hex",
        lambda document: _entry(document, "allocations").update(public_key="zz"),
    ),
    ("amount-not-positive", lambda document: _entry(document, "allocations").update(amount=0)),
    ("amount-is-bool", lambda document: _entry(document, "allocations").update(amount=True)),
    (
        "duplicate-address-and-asset",
        lambda document: cast("list[object]", document["allocations"]).append(
            dict(_entry(document, "allocations"))
        ),
    ),
    (
        "asset-not-lowercase-hex",
        lambda document: _entry(document, "allocations", 1).update(asset=C960_ASSET_ID.upper()),
    ),
    (
        "asset-not-hex",
        lambda document: _entry(document, "allocations", 1).update(asset="zz" * 32),
    ),
]


@pytest.mark.parametrize(
    "mutate", [case[1] for case in ALLOCATION_CASES], ids=[case[0] for case in ALLOCATION_CASES]
)
def test_a_malformed_allocation_is_refused(mutate: Callable[[dict[str, object]], None]) -> None:
    """A premine is the one place a wrong public key is unrecoverable, not just wrong.

    Ed25519 is not key-recoverable, so an allocation whose key does not derive
    its address would make the coins permanently unspendable -- silently.
    """
    document = _base_document()
    mutate(document)
    with pytest.raises(GenesisError):
        parse_genesis_document(UNPINNED, document)


def test_an_allocation_public_key_must_derive_its_address() -> None:
    """The refusal names both addresses, because the operator has to fix one of them."""
    document = _base_document()
    stranger = _allocation(index=3)
    _entry(document, "allocations").update(public_key=stranger.public_key)
    with pytest.raises(GenesisError, match="derives"):
        parse_genesis_document(UNPINNED, document)


POOL_CASES: list[tuple[str, Callable[[dict[str, object]], None]]] = [
    ("not-a-list", lambda document: document.update(pools={})),
    ("item-not-an-object", lambda document: _replace(document, "pools", 0, "pool")),
    ("unknown-field", lambda document: _entry(document, "pools").update(lock_minimum=1)),
    (
        "creator-not-an-address",
        lambda document: _entry(document, "pools").update(creator="sccpt1nope"),
    ),
    ("amount-not-positive", lambda document: _entry(document, "pools").update(amount_a=0)),
    ("amount-is-bool", lambda document: _entry(document, "pools").update(amount_b=False)),
    (
        "same-asset-both-sides",
        lambda document: _entry(document, "pools").update(asset_a=C960_ASSET_ID),
    ),
    (
        "duplicate-pool",
        lambda document: cast("list[object]", document["pools"]).append(
            dict(_entry(document, "pools"))
        ),
    ),
    (
        "unknown-asset",
        lambda document: _entry(document, "pools").update(asset_b="ab" * 32),
    ),
]


@pytest.mark.parametrize(
    "mutate", [case[1] for case in POOL_CASES], ids=[case[0] for case in POOL_CASES]
)
def test_a_malformed_genesis_pool_is_refused(mutate: Callable[[dict[str, object]], None]) -> None:
    """A pool at height 0 is a price nobody can arbitrage yet, so it must be exact."""
    document = _base_document()
    mutate(document)
    with pytest.raises(GenesisError):
        parse_genesis_document(UNPINNED, document)


def test_a_genesis_pool_cannot_commit_an_asset_the_chain_never_registered() -> None:
    """The variant check runs against the genesis token records, not ``NetworkParams``."""
    document = _base_document()
    _entry(document, "pools").update(asset_b="ab" * 32)
    with pytest.raises(GenesisError, match="unknown asset"):
        parse_genesis_document(UNPINNED, document)


HTLC_CASES: list[tuple[str, Callable[[dict[str, object]], None]]] = [
    ("not-a-list", lambda document: document.update(htlcs={})),
    ("item-not-an-object", lambda document: _replace(document, "htlcs", 0, "bridge")),
    ("unknown-field", lambda document: _entry(document, "htlcs").update(expiry_height=1)),
    (
        "sender-not-an-address",
        lambda document: _entry(document, "htlcs").update(sender="sccpt1nope"),
    ),
    (
        "beneficiary-not-an-address",
        lambda document: _entry(document, "htlcs").update(beneficiary="sccpt1nope"),
    ),
    ("hashlock-missing", lambda document: _entry(document, "htlcs").update(hashlock=7)),
    ("amount-not-positive", lambda document: _entry(document, "htlcs").update(amount=0)),
    (
        "timelock-not-an-int",
        lambda document: _entry(document, "htlcs").update(timelock_height="100"),
    ),
    ("nonce-negative", lambda document: _entry(document, "htlcs").update(nonce=-1)),
    (
        "created-at-height-nonzero",
        lambda document: _entry(document, "htlcs").update(created_at_height=1),
    ),
    (
        "closed-at-height-nonzero",
        lambda document: _entry(document, "htlcs").update(closed_at_height=5),
    ),
    ("status-unknown", lambda document: _entry(document, "htlcs").update(status="cancelled")),
    ("preimage-not-a-string", lambda document: _entry(document, "htlcs").update(preimage=7)),
    ("claimed-without-preimage", lambda document: _entry(document, "htlcs").update(preimage=None)),
    ("claimed-preimage-not-hex", lambda document: _entry(document, "htlcs").update(preimage="zz")),
    (
        "claimed-preimage-wrong",
        lambda document: _entry(document, "htlcs").update(preimage="ab" * 32),
    ),
    (
        "preimage-on-a-locked-record",
        lambda document: _entry(document, "htlcs").update(status="locked"),
    ),
    (
        "locked-without-a-timelock",
        lambda document: _entry(document, "htlcs").update(
            status="locked", preimage=None, timelock_height=0
        ),
    ),
    (
        "duplicate-htlc",
        lambda document: cast("list[object]", document["htlcs"]).append(
            dict(_entry(document, "htlcs"))
        ),
    ),
]


@pytest.mark.parametrize(
    "mutate", [case[1] for case in HTLC_CASES], ids=[case[0] for case in HTLC_CASES]
)
def test_a_malformed_genesis_htlc_is_refused(mutate: Callable[[dict[str, object]], None]) -> None:
    """An HTLC at height 0 is escrow that no timeout will ever release.

    So the same rules a live lock obeys are checked here, and the ones a genesis
    record cannot satisfy -- a preimage on a locked record, a claim without one --
    are refused rather than normalised.
    """
    document = _base_document()
    mutate(document)
    with pytest.raises(GenesisError):
        parse_genesis_document(UNPINNED, document)


TOKEN_CASES: list[tuple[str, Callable[[dict[str, object]], None]]] = [
    ("not-a-list", lambda document: document.update(tokens={})),
    ("item-not-an-object", lambda document: _replace(document, "tokens", 0, "C960")),
    ("unknown-field", lambda document: _entry(document, "tokens").update(symbol="C960")),
    ("not-a-token-record", lambda document: document.update(tokens=[{"name": C960_VARIANT}])),
    ("ticket-missing", lambda document: _drop(document, "ticket")),
    ("ruleset-missing", lambda document: _drop(document, "ruleset")),
    (
        "registered-after-genesis",
        lambda document: _entry(document, "tokens").update(registered_at_height=1),
    ),
    (
        "owner-not-an-address",
        lambda document: _entry(document, "tokens").update(owner="sccpt1nope"),
    ),
    (
        "duplicate-ticket",
        lambda document: cast("list[object]", document["tokens"]).append(
            dict(_entry(document, "tokens"))
        ),
    ),
]


@pytest.mark.parametrize(
    "mutate", [case[1] for case in TOKEN_CASES], ids=[case[0] for case in TOKEN_CASES]
)
def test_a_malformed_genesis_token_is_refused(mutate: Callable[[dict[str, object]], None]) -> None:
    """A genesis token is a *registration*, not a premint.

    Requiring a ticket, a ruleset and zero supply keeps the height-0 record the
    same shape a ``register_token`` transaction produces, so nothing downstream
    has to know that a token can arrive at genesis at all.
    """
    document = _base_document()
    mutate(document)
    with pytest.raises(GenesisError):
        parse_genesis_document(UNPINNED, document)


def _apply_allocations() -> tuple[GenesisAllocation, GenesisAllocation, GenesisAllocation]:
    """The three allocations every apply-layer case starts from."""
    return (
        _allocation(21 * COINS),
        _allocation(10 * COINS, asset=C960_ASSET_ID),
        _allocation(COINS, index=1),
    )


def _bridge_htlc(**overrides: object) -> GenesisHtlc:
    """A claimed bridge record the deployment helpers would commit, before an override."""
    sender, _creator_variant, beneficiary = _apply_allocations()
    fields: dict[str, object] = {
        "sender": sender.address,
        "beneficiary": beneficiary.address,
        "hashlock": genesis.testnet_bridge_hashlock(),
        "amount": COINS,
        "timelock_height": 100,
        "status": HtlcStatus.CLAIMED,
        "preimage": genesis.testnet_bridge_preimage(),
        "closed_at_height": 0,
        "nonce": 9,
    }
    fields.update(overrides)
    return GenesisHtlc(**fields)  # type: ignore[arg-type]


def _pool(**overrides: object) -> GenesisPool:
    """The genesis pool the base document commits, before an override."""
    creator, _creator_variant, _beneficiary = _apply_allocations()
    fields: dict[str, object] = {
        "creator": creator.address,
        "asset_a": "",
        "amount_a": 10 * COINS,
        "asset_b": C960_ASSET_ID,
        "amount_b": 5 * COINS,
    }
    fields.update(overrides)
    return GenesisPool(**fields)  # type: ignore[arg-type]


def _build(**overrides: object) -> tuple[Block, State]:
    """``build_genesis`` on the base allocations, with one argument replaced."""
    arguments: dict[str, object] = {
        "timestamp": 1_700_000_000,
        "allocations": _apply_allocations(),
        "tokens": (_token(),),
    }
    arguments.update(overrides)
    return build_genesis(UNPINNED, **arguments)  # type: ignore[arg-type]


APPLY_CASES: list[tuple[str, Callable[[], object]]] = [
    (
        "pool-creator-not-an-address",
        lambda: _build(
            pools=(
                GenesisPool(
                    creator="sccpt1nope",
                    asset_a="",
                    amount_a=COINS,
                    asset_b=C960_ASSET_ID,
                    amount_b=COINS,
                ),
            )
        ),
    ),
    (
        "duplicate-pool",
        lambda: _build(pools=(_pool(), _pool())),
    ),
    (
        "htlc-sender-not-an-address",
        lambda: _build(htlcs=(_bridge_htlc(sender="sccpt1nope"),)),
    ),
    (
        "htlc-beneficiary-not-an-address",
        lambda: _build(htlcs=(_bridge_htlc(beneficiary="sccpt1nope"),)),
    ),
    (
        "htlc-created-after-genesis",
        lambda: _build(htlcs=(_bridge_htlc(created_at_height=1),)),
    ),
    (
        "htlc-closed-after-genesis",
        lambda: _build(htlcs=(_bridge_htlc(closed_at_height=1),)),
    ),
    (
        "claimed-htlc-without-preimage",
        lambda: _build(htlcs=(_bridge_htlc(preimage=None),)),
    ),
    (
        "claimed-htlc-preimage-not-hex",
        lambda: _build(htlcs=(_bridge_htlc(preimage="zz"),)),
    ),
    (
        "preimage-on-a-locked-htlc",
        lambda: _build(htlcs=(_bridge_htlc(status=HtlcStatus.LOCKED, closed_at_height=None),)),
    ),
    (
        "locked-htlc-without-a-timelock",
        lambda: _build(
            htlcs=(
                _bridge_htlc(
                    status=HtlcStatus.LOCKED,
                    preimage=None,
                    closed_at_height=None,
                    timelock_height=0,
                ),
            )
        ),
    ),
    (
        "duplicate-htlc",
        lambda: _build(htlcs=(_bridge_htlc(), _bridge_htlc())),
    ),
    (
        "duplicate-token-name",
        lambda: _build(tokens=(_token(), _token())),
    ),
]


@pytest.mark.parametrize(
    "case", [case[1] for case in APPLY_CASES], ids=[case[0] for case in APPLY_CASES]
)
def test_the_applier_refuses_what_the_parser_refuses(case: Callable[[], object]) -> None:
    """``build_genesis`` is the programmatic entry point, so it carries the same checks.

    A deployment helper or a test that skips the JSON layer must not be able to
    commit a pool, an HTLC or a conflicting key that the document layer would
    have rejected.
    """
    with pytest.raises(GenesisError):
        case()


def test_a_refunded_genesis_htlc_has_no_net_ledger_effect() -> None:
    """A refunded record already paid the sender back, so the allocation *is* the balance.

    It is still committed and still checked: the sender must have been able to
    lock the amount, which is what "no net effect" means rather than "no effect".
    """
    sender, creator_variant, beneficiary = _apply_allocations()
    refunded = _bridge_htlc(
        status=HtlcStatus.REFUNDED, preimage=None, closed_at_height=0, timelock_height=50
    )
    _block, with_record = _build(htlcs=(refunded,))
    _block, without_record = _build()
    assert (
        with_record.account(sender.address).balance
        == without_record.account(sender.address).balance
    )
    assert len(with_record.htlcs) == 1
    record = next(iter(with_record.htlcs.values()))
    assert record.status is HtlcStatus.REFUNDED
    assert record.preimage is None
    assert with_record.account(beneficiary.address).balance == beneficiary.amount
    assert (
        with_record.account(creator_variant.address).assets[C960_ASSET_ID] == creator_variant.amount
    )


def test_an_uncapped_variant_needs_no_supply_check() -> None:
    """``max_supply is None`` means "no cap", which is a rule, not a missing check."""
    uncapped = TokenRecord(
        name=C960_VARIANT,
        variant=c960_token().model_copy(update={"max_supply": None}),
        owner=zero_address(UNPINNED),
        registered_at_height=0,
    )
    allocations = (_allocation(50 * COINS), _allocation(10 * COINS, asset=C960_ASSET_ID))
    _block, state = build_genesis(
        UNPINNED, timestamp=1_700_000_000, allocations=allocations, tokens=(uncapped,)
    )
    assert state.minted_assets == {C960_ASSET_ID: 10 * COINS}


def test_a_declared_miner_is_written_to_the_document_and_the_header() -> None:
    """The header's miner is the first allocation by default; a document can name another."""
    allocations = (_allocation(), _allocation(COINS, index=1))
    miner = allocations[1].address
    document = genesis_document(
        UNPINNED, timestamp=1_700_000_000, allocations=allocations, miner=miner
    )
    assert document["miner"] == miner
    block, state = parse_genesis_document(UNPINNED, document)
    assert block.header.miner == miner
    assert state.tip_hash == block_hash(block.header)


def test_a_genesis_file_must_contain_an_object(tmp_path: Path) -> None:
    path = tmp_path / "genesis.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(GenesisError, match="must contain an object"):
        load_genesis(path, UNPINNED)


def test_the_test_network_helpers_are_test_only() -> None:
    """A negative index and a mainnet faucet are both "you asked the wrong thing"."""
    with pytest.raises(GenesisError, match="non-negative"):
        demo_keypair(-1)
    with pytest.raises(GenesisError, match="has no faucet"):
        genesis.faucet_keypair("mainnet")
