"""The small Ethereum JSON-RPC surface the CLI bridge needs.

The browser bridge signs the Ethereum leg with an EIP-1193 wallet. The CLI has
no browser, so this module speaks JSON-RPC to the node named by the ZQWX
network's bridge environment. There are two sending modes:

- an **unlocked account** at the endpoint, through ``eth_sendTransaction``. That
  is the devnet case: Anvil prefunds and unlocks its test accounts;
- a **key file the operator names**, through ``eth_sendRawTransaction`` and
  :mod:`sccp.bridge.evm`. This is the path for Sepolia or mainnet, where a hosted
  RPC never holds an unlocked key.

Only three contract calls are used -- ``lock``, ``claim`` and ``refund`` -- plus
the read-only ``getLock``. Their selectors and the ``Locked`` event topic are
pinned constants so this module does not need a keccak dependency for calldata.

Answers from the endpoint are treated as hostile. A receipt must be for the
transaction that was sent, from the account that sent it, to the contract that
was named, and no further ahead than the tip the endpoint reports; ``getLock``
must return exactly the seven words of the struct; and a lock this module creates
must be in the future and within :data:`sccp.bridge.orders.MAX_ETH_TIMELOCK`.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from sccp.bridge.config import ADDRESS_PATTERN, EthEnvironment
from sccp.bridge.evm import (
    EVMError,
    LegacyTransaction,
    eth_address,
    parse_private_key,
    sign_legacy,
)
from sccp.bridge.orders import MAX_ETH_TIMELOCK
from sccp.errors import ProtocolError

LOCK_SELECTOR: Final = "c06aea5d"
CLAIM_SELECTOR: Final = "84cc9dfb"
REFUND_SELECTOR: Final = "7249fbb6"
GET_LOCK_SELECTOR: Final = "d6f27b58"
LOCKED_TOPIC: Final = "0x3d0ef7f4c5b5934e6cab6328a293eab713091d7ec133d6007b8821459344b6e8"
"""``keccak256("Locked(bytes32,address,address,bytes32,uint64,uint256)")``."""

MAX_UINT64: Final = 2**64 - 1
MAX_UINT256: Final = 2**256 - 1
MIN_GAS: Final = 21_000
"""Gas floor for a locally signed call: the intrinsic cost of any transaction."""

GAS_HEADROOM: Final = 120
"""Percent of the estimated gas to offer.

``eth_estimateGas`` is a simulation of the current state; the transaction is
mined against a later one. Twenty percent is the usual allowance for a storage
write that was cold during the estimate, and unused gas is refunded.
"""


class EthBridgeError(ProtocolError):
    """A malformed request, receipt or contract answer on the Ethereum leg."""


@dataclass(frozen=True, slots=True)
class EthLock:
    """One ``EthHtlc.Lock`` struct as ``getLock`` returns it."""

    depositor: str
    beneficiary: str
    hashlock: str
    timelock: int
    amount: int
    claimed: bool
    refunded: bool


def _word(value: int) -> str:
    if value < 0 or value > MAX_UINT256:
        raise EthBridgeError("a value does not fit one ABI word")
    return f"{value:064x}"


def _address_word(value: str) -> str:
    if not ADDRESS_PATTERN.fullmatch(value):
        raise EthBridgeError(f"{value!r} is not a 0x-prefixed 20-byte address")
    return f"{int(value, 16):064x}"


def _digest(value: str, label: str) -> str:
    if len(value) != 64 or value != value.lower():
        raise EthBridgeError(f"{label} must be 32-byte lowercase hex")
    try:
        bytes.fromhex(value)
    except ValueError:
        raise EthBridgeError(f"{label} must be hexadecimal") from None
    return value


def encode_lock(hashlock: str, timelock: int, beneficiary: str) -> str:
    """Calldata for ``lock(bytes32,uint64,address)``."""
    if timelock < 0 or timelock > MAX_UINT64:
        raise EthBridgeError("the Ethereum timelock must fit uint64")
    return (
        f"0x{LOCK_SELECTOR}{_digest(hashlock, 'hashlock')}"
        f"{_word(timelock)}{_address_word(beneficiary)}"
    )


def encode_claim(lock_id: str, preimage: str) -> str:
    """Calldata for ``claim(bytes32,bytes32)``."""
    return f"0x{CLAIM_SELECTOR}{_digest(lock_id, 'lock id')}{_digest(preimage, 'preimage')}"


def encode_refund(lock_id: str) -> str:
    """Calldata for ``refund(bytes32)``."""
    return f"0x{REFUND_SELECTOR}{_digest(lock_id, 'lock id')}"


def encode_get_lock(lock_id: str) -> str:
    """Calldata for ``getLock(bytes32)``."""
    return f"0x{GET_LOCK_SELECTOR}{_digest(lock_id, 'lock id')}"


def _rpc(url: str, method: str, params: Sequence[object], *, timeout: float = 10.0) -> object:
    """One JSON-RPC call, with a readable error when the node refuses it."""
    try:
        response = httpx.post(
            url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": list(params)},
            timeout=timeout,
        )
        response.raise_for_status()
        document = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise EthBridgeError(f"cannot reach the Ethereum RPC at {url}: {exc}") from None
    if not isinstance(document, Mapping):
        raise EthBridgeError(f"{method} returned no JSON-RPC object")
    error = document.get("error")
    if error is not None:
        raise EthBridgeError(f"{method} failed: {error}")
    return document.get("result")


def _hex_int(value: object, label: str) -> int:
    if not isinstance(value, str) or not value.startswith("0x"):
        raise EthBridgeError(f"{label} must be a 0x-prefixed hexadecimal string")
    try:
        return int(value, 16)
    except ValueError:
        raise EthBridgeError(f"{label} is not hexadecimal") from None


def chain_id(url: str) -> int:
    """The RPC's current chain id."""
    return _hex_int(_rpc(url, "eth_chainId", []), "eth_chainId")


def block_number(url: str) -> int:
    """The RPC's current block number."""
    return _hex_int(_rpc(url, "eth_blockNumber", []), "eth_blockNumber")


def assert_environment(environment: EthEnvironment, *, url: str | None = None) -> str:
    """Return the RPC URL after checking its chain id matches ``environment``."""
    rpc_url = url or environment.rpc_url
    if rpc_url is None:
        raise EthBridgeError(
            f"no Ethereum RPC is configured for {environment.network}; set SCCP_ETH_RPC_URL"
        )
    actual = chain_id(rpc_url)
    if actual != environment.chain_id:
        raise EthBridgeError(
            f"the RPC at {rpc_url} is on chain {actual}, "
            f"but {environment.network} bridges to chain {environment.chain_id}"
        )
    return rpc_url


def check_eth_timelock(timelock: int, now: int) -> None:
    """Refuse an ETH lock that is already expired or more than a week away.

    The SCCP leg of a bridge order is derived from the ETH leg, so an unbounded
    ``timelock`` would be an unbounded ZQWX lock for the maker. ``EthHtlc``
    enforces the same ceiling (``MAX_TIMELOCK``) and the order book enforces it in
    :func:`sccp.bridge.orders.verify_take`; this is the third place a lock can be
    created, so it checks the same bounds before spending gas on a revert.
    """
    if timelock <= now:
        raise EthBridgeError(
            f"the Ethereum timelock {timelock} is not in the future (now is {now})"
        )
    if timelock > now + MAX_ETH_TIMELOCK:
        raise EthBridgeError(
            f"the Ethereum timelock is more than {MAX_ETH_TIMELOCK} seconds "
            f"({MAX_ETH_TIMELOCK // 86_400} days) away; the contract and the order book "
            f"both cap it, so the latest this bridge locks is {now + MAX_ETH_TIMELOCK}"
        )


def read_private_key_file(path: str | Path) -> int:
    """Read a mode-checked file holding one 32-byte hex Ethereum private key.

    The file is key material, so it gets the same group/other permission check as
    an SCCP passphrase or seed file: a world-readable key is not a secret.
    """
    target = Path(path)
    try:
        status = target.stat()
        text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise EthBridgeError(f"cannot read Ethereum key file {target}: {exc}") from exc
    if status.st_mode & 0o077:
        raise EthBridgeError(
            f"Ethereum key file {target} is accessible by group or others; chmod 600 it"
        )
    try:
        return parse_private_key(text)
    except EVMError as exc:
        raise EthBridgeError(f"Ethereum key file {target}: {exc}") from None


def _transaction_bytes(data: str) -> bytes:
    if not data.startswith("0x"):
        raise EthBridgeError("calldata must be 0x-prefixed")
    try:
        return bytes.fromhex(data[2:])
    except ValueError:
        raise EthBridgeError("calldata must be hexadecimal") from None


def _gas_limit(url: str, *, sender: str, contract: str, data: str, value: int) -> int:
    """Estimate gas and leave headroom for the state to move under us."""
    estimate = _hex_int(
        _rpc(
            url,
            "eth_estimateGas",
            [{"from": sender, "to": contract, "data": data, "value": f"0x{value:x}"}],
        ),
        "eth_estimateGas",
    )
    return max(MIN_GAS, estimate * GAS_HEADROOM // 100)


def _send_signed(
    url: str,
    *,
    sender: str,
    contract: str,
    data: str,
    value: int,
    private_key: int,
) -> str:
    """Sign an EIP-155 transaction locally, broadcast it, and return its hash."""
    derived = eth_address(private_key)
    if derived != sender:
        raise EthBridgeError(f"the Ethereum key file controls {derived}, not {sender}")
    transaction = LegacyTransaction(
        chain_id=chain_id(url),
        nonce=_hex_int(
            _rpc(url, "eth_getTransactionCount", [sender, "pending"]),
            "eth_getTransactionCount",
        ),
        gas_price=_hex_int(_rpc(url, "eth_gasPrice", []), "eth_gasPrice"),
        gas=_gas_limit(url, sender=sender, contract=contract, data=data, value=value),
        to=contract,
        value=value,
        data=_transaction_bytes(data),
    )
    signed = sign_legacy(transaction, private_key)
    accepted = _rpc(url, "eth_sendRawTransaction", [signed.raw])
    if not isinstance(accepted, str) or not accepted.startswith("0x") or len(accepted) != 66:
        raise EthBridgeError("eth_sendRawTransaction returned no transaction hash")
    if accepted.lower() != signed.hash:
        raise EthBridgeError(
            f"the endpoint accepted a different transaction ({accepted.lower()}) than the "
            f"one signed here ({signed.hash})"
        )
    return signed.hash


def send_transaction(
    url: str,
    *,
    sender: str,
    contract: str,
    data: str,
    value: int = 0,
    private_key: int | None = None,
) -> str:
    """Send ``data`` to ``contract`` and return the transaction hash.

    With ``private_key`` the transaction is signed here and broadcast raw;
    without it the endpoint signs from an account it has unlocked.
    """
    if not ADDRESS_PATTERN.fullmatch(sender):
        raise EthBridgeError(f"{sender!r} is not a 0x-prefixed 20-byte address")
    if not ADDRESS_PATTERN.fullmatch(contract):
        raise EthBridgeError(f"{contract!r} is not a 0x-prefixed 20-byte address")
    if value < 0 or value > MAX_UINT256:
        raise EthBridgeError("the ETH value must fit uint256")
    if private_key is not None:
        return _send_signed(
            url,
            sender=sender,
            contract=contract,
            data=data,
            value=value,
            private_key=private_key,
        )
    result = _rpc(
        url,
        "eth_sendTransaction",
        [
            {
                "from": sender,
                "to": contract,
                "data": data,
                "value": f"0x{value:x}",
            }
        ],
    )
    if not isinstance(result, str) or not result.startswith("0x") or len(result) != 66:
        raise EthBridgeError("eth_sendTransaction returned no transaction hash")
    return result.lower()


def receipt(url: str, tx_hash: str) -> Mapping[str, object] | None:
    """One transaction receipt, or ``None`` while it is still pending."""
    normalized = tx_hash.lower()
    _digest(normalized.removeprefix("0x"), "transaction hash")
    if not normalized.startswith("0x"):
        normalized = f"0x{normalized}"
    result = _rpc(url, "eth_getTransactionReceipt", [normalized])
    if result is None:
        return None
    if not isinstance(result, Mapping):
        raise EthBridgeError("eth_getTransactionReceipt returned no object")
    return result


def _confirmed_receipt(
    url: str,
    tx_hash: str,
    confirmations: int,
    *,
    contract: str | None = None,
    sender: str | None = None,
) -> Mapping[str, object] | None:
    """One poll: the receipt once it has ``confirmations`` blocks, else ``None``.

    Everything the endpoint can lie about is checked as soon as a receipt
    appears rather than once it is deep enough: a transaction that reverted or
    was sent by another account is still wrong later, and a caller waiting for
    depth should hear about it now.
    """
    found = receipt(url, tx_hash)
    if found is None:
        return None
    wanted_hash = tx_hash.lower()
    if not wanted_hash.startswith("0x"):
        wanted_hash = f"0x{wanted_hash}"
    mined = _hex_int(found.get("blockNumber"), "receipt blockNumber")
    tip = block_number(url)
    if mined > tip:
        raise EthBridgeError(f"the receipt claims block {mined} but the endpoint's tip is {tip}")
    reported_hash = found.get("transactionHash")
    if isinstance(reported_hash, str) and reported_hash.lower() != wanted_hash:
        raise EthBridgeError(f"the receipt is for {reported_hash.lower()}, not {wanted_hash}")
    if contract is not None:
        recipient = _receipt_address(found, "to")
        if recipient != contract.lower():
            raise EthBridgeError(f"the receipt was sent to {recipient}, not {contract.lower()}")
    if sender is not None:
        origin = _receipt_address(found, "from")
        if origin != sender.lower():
            raise EthBridgeError(f"the receipt came from {origin}, not {sender.lower()}")
    if _hex_int(found.get("status"), "receipt status") != 1:
        raise EthBridgeError("the Ethereum transaction reverted")
    if tip - mined + 1 < confirmations:
        return None
    return found


def verify_lock_receipt(
    url: str,
    contract: str,
    tx_hash: str,
    *,
    confirmations: int,
    depositor: str,
    beneficiary: str,
    hashlock: str,
    timelock: int,
    amount: int,
) -> EthLock:
    """Check that ``tx_hash`` mined the lock a take claims it did, without waiting.

    A node admitting a take has to answer now, so this is
    :func:`wait_for_receipt` without the polling: the receipt must already hold
    ``confirmations`` blocks, must come from ``depositor`` to ``contract``, must
    emit the contract's ``Locked`` event, and the lock that event names must read
    back from ``getLock`` with exactly the depositor, beneficiary, hashlock,
    timelock and amount the take named.

    Without this a take is only a signature -- it need not be backed by any ETH
    at all -- and the maker would lock ZQWX against nothing and lose it.
    """
    if confirmations < 1:
        raise EthBridgeError("confirmations must be positive")
    found = _confirmed_receipt(url, tx_hash, confirmations, contract=contract, sender=depositor)
    if found is None:
        raise EthBridgeError(
            f"the Ethereum lock {tx_hash.lower()} is not yet {confirmations} confirmations deep"
        )
    lock_id = lock_id_from_receipt(found, contract)
    return verify_lock(
        url,
        contract,
        lock_id,
        depositor=depositor,
        beneficiary=beneficiary,
        hashlock=hashlock,
        timelock=timelock,
        amount=amount,
    )


def wait_for_receipt(
    url: str,
    tx_hash: str,
    confirmations: int,
    *,
    contract: str | None = None,
    sender: str | None = None,
    timeout_seconds: float = 300.0,
    sleep: Callable[[float], None] = time.sleep,
    poll_seconds: float = 1.0,
) -> Mapping[str, object]:
    """Wait for ``confirmations`` blocks, then return a successful receipt.

    ``contract`` and ``sender`` name what the receipt must contain. A receipt that
    reports a different transaction, or a block ahead of the tip the same endpoint
    reports, is refused: the endpoint is the only source for both, and a receipt
    it invents must not become a bridge proof of payment.
    """
    if confirmations < 1:
        raise EthBridgeError("confirmations must be positive")
    deadline = time.monotonic() + timeout_seconds
    while True:
        found = _confirmed_receipt(url, tx_hash, confirmations, contract=contract, sender=sender)
        if found is not None:
            return found
        if time.monotonic() >= deadline:
            raise EthBridgeError("timed out waiting for Ethereum confirmations")
        sleep(poll_seconds)


def _receipt_address(found: Mapping[str, object], field: str) -> str:
    """One ``from``/``to`` field of a receipt, lowercased."""
    value = found.get(field)
    if not isinstance(value, str) or not ADDRESS_PATTERN.fullmatch(value):
        raise EthBridgeError(f"the receipt has no {field!r} address")
    return value.lower()


def _logs(found: Mapping[str, object]) -> Sequence[Mapping[str, object]]:
    raw = found.get("logs")
    if not isinstance(raw, list):
        return ()
    return [entry for entry in raw if isinstance(entry, Mapping)]


def lock_id_from_receipt(found: Mapping[str, object], contract: str) -> str:
    """The id in the ``Locked`` event emitted by ``contract``."""
    wanted = contract.lower()
    for entry in _logs(found):
        address = entry.get("address")
        topics = entry.get("topics")
        if not isinstance(address, str) or address.lower() != wanted:
            continue
        if not isinstance(topics, list) or len(topics) < 2:
            continue
        if str(topics[0]).lower() != LOCKED_TOPIC:
            continue
        lock_id = topics[1]
        if not isinstance(lock_id, str):
            break
        return lock_id.removeprefix("0x").lower()
    raise EthBridgeError("the Ethereum lock emitted no Locked event")


def get_lock(url: str, contract: str, lock_id: str) -> EthLock:
    """Read one lock through ``getLock``."""
    result = _rpc(
        url,
        "eth_call",
        [{"to": contract, "data": encode_get_lock(lock_id)}, "latest"],
    )
    if not isinstance(result, str) or not result.startswith("0x"):
        raise EthBridgeError("getLock returned no ABI data")
    body = result[2:]
    if len(body) != 64 * 7:
        raise EthBridgeError(f"getLock must return exactly seven ABI words, not {len(body) // 64}")
    words = [body[index : index + 64] for index in range(0, 64 * 7, 64)]
    try:
        values = [int(word, 16) for word in words]
    except ValueError:
        raise EthBridgeError("getLock returned non-hex ABI words") from None
    return EthLock(
        depositor=f"0x{values[0]:040x}",
        beneficiary=f"0x{values[1]:040x}",
        hashlock=f"{values[2]:064x}",
        timelock=values[3],
        amount=values[4],
        claimed=values[5] != 0,
        refunded=values[6] != 0,
    )


def verify_lock(
    url: str,
    contract: str,
    lock_id: str,
    *,
    depositor: str,
    beneficiary: str,
    hashlock: str,
    timelock: int,
    amount: int,
) -> EthLock:
    """Check a lock against the fields a take names, and that it is still open."""
    stored = get_lock(url, contract, lock_id)
    if stored.depositor.lower() != depositor.lower():
        raise EthBridgeError("the Ethereum lock has a different depositor")
    if stored.beneficiary.lower() != beneficiary.lower():
        raise EthBridgeError("the Ethereum lock pays a different beneficiary")
    if stored.hashlock != hashlock.lower():
        raise EthBridgeError("the Ethereum lock has a different hashlock")
    if (stored.timelock, stored.amount) != (timelock, amount):
        raise EthBridgeError("the Ethereum lock has a different timelock or amount")
    if stored.claimed or stored.refunded:
        raise EthBridgeError("the Ethereum lock is already closed")
    return stored


def lock_eth(
    url: str,
    contract: str,
    *,
    sender: str,
    hashlock: str,
    timelock: int,
    beneficiary: str,
    value: int,
    confirmations: int,
    private_key: int | None = None,
    now: int | None = None,
) -> tuple[str, str]:
    """Lock ETH and return ``(tx_hash, lock_id)`` after confirmations."""
    check_eth_timelock(timelock, int(time.time()) if now is None else now)
    tx_hash = send_transaction(
        url,
        sender=sender,
        contract=contract,
        data=encode_lock(hashlock, timelock, beneficiary),
        value=value,
        private_key=private_key,
    )
    found = wait_for_receipt(url, tx_hash, confirmations, contract=contract, sender=sender)
    return tx_hash, lock_id_from_receipt(found, contract)


def claim_eth(
    url: str,
    contract: str,
    *,
    sender: str,
    lock_id: str,
    preimage: str,
    confirmations: int,
    private_key: int | None = None,
) -> str:
    """Claim ETH with the shared preimage and return the transaction hash."""
    tx_hash = send_transaction(
        url,
        sender=sender,
        contract=contract,
        data=encode_claim(lock_id, preimage),
        private_key=private_key,
    )
    wait_for_receipt(url, tx_hash, confirmations, contract=contract, sender=sender)
    return tx_hash


def refund_eth(
    url: str,
    contract: str,
    *,
    sender: str,
    lock_id: str,
    confirmations: int,
    private_key: int | None = None,
) -> str:
    """Refund an expired ETH lock to its depositor."""
    tx_hash = send_transaction(
        url,
        sender=sender,
        contract=contract,
        data=encode_refund(lock_id),
        private_key=private_key,
    )
    wait_for_receipt(url, tx_hash, confirmations, contract=contract, sender=sender)
    return tx_hash


__all__ = [
    "GAS_HEADROOM",
    "LOCKED_TOPIC",
    "MAX_ETH_TIMELOCK",
    "MIN_GAS",
    "EthBridgeError",
    "EthLock",
    "assert_environment",
    "block_number",
    "chain_id",
    "check_eth_timelock",
    "claim_eth",
    "encode_claim",
    "encode_get_lock",
    "encode_lock",
    "encode_refund",
    "get_lock",
    "lock_eth",
    "lock_id_from_receipt",
    "read_private_key_file",
    "receipt",
    "refund_eth",
    "send_transaction",
    "verify_lock",
    "verify_lock_receipt",
    "wait_for_receipt",
]
