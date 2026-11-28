"""The dependency-free Ethereum primitives: Keccak-256, secp256k1, RLP, EIP-155.

Every claim here is pinned to something published outside this repository: the
``EthHtlc`` selectors and ``Locked`` topic for Keccak, and the EIP-155 worked
example for the transaction encoding, the signature and the sender address.
"""

from __future__ import annotations

import pytest

from sccp.bridge.eth import (
    CLAIM_SELECTOR,
    GET_LOCK_SELECTOR,
    LOCK_SELECTOR,
    LOCKED_TOPIC,
    REFUND_SELECTOR,
)
from sccp.bridge.evm import (
    MAX_UINT256,
    EVMError,
    LegacyTransaction,
    address_from_public_key,
    eth_address,
    keccak256,
    parse_private_key,
    public_key,
    recover_address,
    rlp_encode,
    sign_digest,
    sign_legacy,
    signing_payload,
    transaction_hash,
)

EIP155_KEY = "46" * 32
"""The key from the EIP-155 example: ``0x4646...46``."""

EIP155_ADDRESS = "0x9d8a62f656a8d1615c1294fd71e9cfb3e4855a4f"

EIP155_SIGNING_PAYLOAD = (
    "ec098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a764000080018080"
)
EIP155_DIGEST = "daf5a779ae972f972197303d7b574746c7ef83eadac0f2791ad23db92e4c8e53"
EIP155_RAW = (
    "f86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a764"
    "00008025a028ef61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9"
    "d8997f761aecb703304b3800ccf555c9f3dc64214b297fb1966a3b6d83"
)
EIP155_R = 18515461264373351373200002665853028612451056578545711640558177340181847433846
EIP155_S = 46948507304638947509940763649030358759909902576025900602547168820602576006531
LOW_S_CEILING = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0


def _eip155_transaction() -> LegacyTransaction:
    """The transaction from the EIP-155 example: 1 ETH to ``0x3535...35``."""
    return LegacyTransaction(
        chain_id=1,
        nonce=9,
        gas_price=20 * 10**9,
        gas=21_000,
        to="0x" + "35" * 20,
        value=10**18,
    )


@pytest.mark.parametrize(
    ("text", "selector"),
    [
        ("lock(bytes32,uint64,address)", LOCK_SELECTOR),
        ("claim(bytes32,bytes32)", CLAIM_SELECTOR),
        ("refund(bytes32)", REFUND_SELECTOR),
        ("getLock(bytes32)", GET_LOCK_SELECTOR),
        ("Locked(bytes32,address,address,bytes32,uint64,uint256)", LOCKED_TOPIC[2:]),
    ],
)
def test_keccak_matches_the_pinned_selectors(text: str, selector: str) -> None:
    assert keccak256(text.encode()).hex().startswith(selector)


def test_keccak_matches_the_empty_digest_every_tool_quotes() -> None:
    assert (
        keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    )


def test_keccak_absorbs_more_than_one_block() -> None:
    # 136 bytes is one rate block, so a second block proves the permutation is
    # chained rather than restarted.
    assert len(keccak256(b"a" * 135)) == 32
    assert keccak256(b"a" * 135) != keccak256(b"a" * 136)
    assert keccak256(b"a" * 136) != keccak256(b"a" * 272)


def test_the_eip155_example_pins_the_payload_and_its_digest() -> None:
    transaction = _eip155_transaction()
    assert signing_payload(transaction).hex() == EIP155_SIGNING_PAYLOAD
    assert keccak256(signing_payload(transaction)).hex() == EIP155_DIGEST


def test_the_eip155_example_pins_the_signed_bytes_and_the_sender() -> None:
    transaction = _eip155_transaction()
    raw = rlp_encode([*transaction.fields(), 37, EIP155_R, EIP155_S])
    assert raw.hex() == EIP155_RAW
    # v = 37 on chain 1 is 35 + 2 * chain_id + parity with parity 0.
    assert recover_address(bytes.fromhex(EIP155_DIGEST), EIP155_R, EIP155_S, 0) == EIP155_ADDRESS
    assert eth_address(parse_private_key(EIP155_KEY)) == EIP155_ADDRESS


def test_a_locally_signed_transaction_recovers_its_own_sender() -> None:
    transaction = _eip155_transaction()
    key = parse_private_key(EIP155_KEY)
    signed = sign_legacy(transaction, key)
    assert signed.raw.startswith("0xf86c098504a817c80082520894")
    assert len(signed.raw) == 2 + len(EIP155_RAW)
    assert signed.hash == transaction_hash(signed.raw)
    # The deterministic nonce differs from the EIP's random one, so v/r/s differ;
    # what is fixed is the shape, and recovery still names the signing key.
    r, s, parity = sign_digest(key, keccak256(signing_payload(transaction)))
    assert bytes.fromhex(signed.raw[2:]) == rlp_encode(
        [*transaction.fields(), 35 + 2 * transaction.chain_id + parity, r, s]
    )
    assert recover_address(keccak256(signing_payload(transaction)), r, s, parity) == EIP155_ADDRESS


def test_signatures_are_deterministic_and_low_s() -> None:
    key = parse_private_key(EIP155_KEY)
    digest = keccak256(b"the same message")
    first = sign_digest(key, digest)
    assert first == sign_digest(key, digest)
    r, s, parity = first
    assert 0 < r < 2**256
    # Ethereum clients reject the upper half of the group order.
    assert 0 < s <= LOW_S_CEILING
    assert parity in (0, 1)


def test_signing_refuses_keys_and_digests_it_cannot_use() -> None:
    with pytest.raises(EVMError, match="not a secp256k1 scalar"):
        sign_digest(0, b"\x00" * 32)
    with pytest.raises(EVMError, match="32-byte digest"):
        sign_digest(parse_private_key(EIP155_KEY), b"short")
    with pytest.raises(EVMError, match="private key has no public key"):
        public_key(0)


def test_private_keys_are_read_only_in_their_canonical_form() -> None:
    assert parse_private_key(EIP155_KEY) == parse_private_key("0x" + EIP155_KEY.upper())
    assert parse_private_key(f"  {EIP155_KEY}\n") == int(EIP155_KEY, 16)
    with pytest.raises(EVMError, match="32 bytes of hex"):
        parse_private_key("46" * 31)
    with pytest.raises(EVMError, match="32 bytes of hex"):
        parse_private_key("zz" * 32)
    with pytest.raises(EVMError, match="not a secp256k1 scalar"):
        parse_private_key("00" * 32)
    with pytest.raises(EVMError, match="not a secp256k1 scalar"):
        parse_private_key("ff" * 32)


def test_recovery_refuses_signatures_outside_the_curve() -> None:
    digest = keccak256(b"anything")
    with pytest.raises(EVMError, match="outside the group order"):
        recover_address(digest, 0, 1, 0)
    with pytest.raises(EVMError, match="outside the group order"):
        recover_address(digest, 1, 0, 0)
    with pytest.raises(EVMError, match="parity must be 0 or 1"):
        recover_address(digest, EIP155_R, EIP155_S, 2)
    with pytest.raises(EVMError, match="not the x of a curve point"):
        recover_address(bytes(32), 5, EIP155_S, 0)


def test_public_key_lengths_are_enforced() -> None:
    with pytest.raises(EVMError, match="64 bytes"):
        address_from_public_key(b"\x01" * 63)
    assert address_from_public_key(public_key(parse_private_key(EIP155_KEY))) == EIP155_ADDRESS


def test_rlp_encodes_the_canonical_forms() -> None:
    assert rlp_encode(b"") == b"\x80"
    assert rlp_encode(b"\x00") == b"\x00"
    assert rlp_encode(b"\x80") == b"\x81\x80"
    assert rlp_encode(b"dog") == b"\x83dog"
    assert rlp_encode(0) == b"\x80"
    assert rlp_encode(127) == b"\x7f"
    assert rlp_encode(128) == b"\x81\x80"
    assert rlp_encode([]) == b"\xc0"
    assert rlp_encode([b"cat", b"dog"]) == b"\xc8\x83cat\x83dog"
    assert rlp_encode(b"a" * 55) == b"\xb7" + b"a" * 55
    assert rlp_encode(b"a" * 56) == b"\xb8\x38" + b"a" * 56
    assert rlp_encode([b"a" * 56]) == b"\xf8\x3a\xb8\x38" + b"a" * 56


def test_rlp_refuses_what_it_cannot_represent() -> None:
    with pytest.raises(EVMError, match="negative integer"):
        rlp_encode(-1)
    with pytest.raises(EVMError, match="wider than 256 bits"):
        rlp_encode(MAX_UINT256 + 1)
    with pytest.raises(EVMError, match="boolean"):
        rlp_encode(True)
    with pytest.raises(EVMError, match="cannot encode str"):
        rlp_encode("not bytes")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("chain_id", 0, "chain id"),
        ("nonce", -1, "nonce"),
        ("gas_price", -1, "gas price"),
        ("gas", 0, "gas limit"),
        ("value", -1, "value"),
        ("to", "0x1234", "20-byte address"),
        ("to", "35" * 20, "20-byte address"),
    ],
)
def test_transaction_fields_are_validated(field: str, value: object, message: str) -> None:
    fields: dict[str, object] = {
        "chain_id": 1,
        "nonce": 0,
        "gas_price": 1,
        "gas": 21_000,
        "to": "0x" + "35" * 20,
        "value": 0,
        "data": b"",
    }
    fields[field] = value
    with pytest.raises(EVMError, match=message):
        LegacyTransaction(**fields).fields()  # type: ignore[arg-type]


def test_a_raw_transaction_hash_needs_hex() -> None:
    expected = "0x" + keccak256(bytes.fromhex(EIP155_RAW)).hex()
    assert transaction_hash("0x" + EIP155_RAW) == expected
    assert transaction_hash(EIP155_RAW) == expected
    with pytest.raises(EVMError, match="hexadecimal"):
        transaction_hash("0xzz")
