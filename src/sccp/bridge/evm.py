"""The handful of Ethereum primitives needed to sign a transaction locally.

The CLI's original path asked the JSON-RPC endpoint to sign from an unlocked
account. That works on Anvil and nowhere else: a hosted endpoint never holds the
key, so on Sepolia or mainnet the operator had to fall back to a browser wallet.
This module removes that dependency with four primitives and no new package:
Keccak-256 (the pre-standard SHA-3 padding Ethereum uses), secp256k1 ECDSA with
deterministic nonces, RLP, and the EIP-155 signing payload.

Nothing here is consensus state, and nothing here replaces the ledger's own hybrid
signatures: it only spares the *sender* of an Ethereum transaction from trusting
the endpoint's account custody.

Correctness is pinned externally rather than by self-consistency. Keccak-256 is
checked against the ``EthHtlc`` selectors and ``Locked`` topic that
:mod:`sccp.bridge.eth` already carries as constants, and the EIP-155 worked
example (nonce 9, 20 gwei, 21000 gas, 1 ETH to ``0x3535...35``, chain 1) fixes the
signing payload, its hash, the recovered address ``0x9d8a...5a4f`` and the exact
signed bytes ``0xf86c...``, so a mistake in RLP, in the signature scalars or in the
``v`` formula cannot pass unnoticed.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass
from hashlib import sha256
from typing import Final

from sccp.bridge.config import ADDRESS_PATTERN
from sccp.errors import ProtocolError

MAX_UINT256: Final = (1 << 256) - 1


class EVMError(ProtocolError):
    """A malformed key, transaction or signature for the Ethereum leg."""


_MASK64: Final = (1 << 64) - 1

_KECCAK_ROUND_CONSTANTS: Final = (
    0x0000000000000001,
    0x0000000000008082,
    0x800000000000808A,
    0x8000000080008000,
    0x000000000000808B,
    0x0000000080000001,
    0x8000000080008081,
    0x8000000000008009,
    0x000000000000008A,
    0x0000000000000088,
    0x0000000080008009,
    0x000000008000000A,
    0x000000008000808B,
    0x800000000000008B,
    0x8000000000008089,
    0x8000000000008003,
    0x8000000000008002,
    0x8000000000000080,
    0x000000000000800A,
    0x800000008000000A,
    0x8000000080008081,
    0x8000000000008080,
    0x0000000080000001,
    0x8000000080008008,
)

_KECCAK_ROTATIONS: Final = (
    0,
    1,
    62,
    28,
    27,
    36,
    44,
    6,
    55,
    20,
    3,
    10,
    43,
    25,
    39,
    41,
    45,
    15,
    21,
    8,
    18,
    2,
    61,
    56,
    14,
)

_KECCAK_RATE: Final = 136
"""Bytes absorbed per block for a 256-bit output: 1088-bit rate, 512-bit capacity."""


def _rotl(value: int, count: int) -> int:
    if count == 0:
        return value
    return ((value << count) | (value >> (64 - count))) & _MASK64


def _keccak_f(state: list[int]) -> None:
    """Keccak-f[1600] on 25 little-endian lanes, in place."""
    for round_constant in _KECCAK_ROUND_CONSTANTS:
        columns = [
            state[x] ^ state[x + 5] ^ state[x + 10] ^ state[x + 15] ^ state[x + 20]
            for x in range(5)
        ]
        for x in range(5):
            delta = columns[(x - 1) % 5] ^ _rotl(columns[(x + 1) % 5], 1)
            for y in range(5):
                state[x + 5 * y] ^= delta
        rotated = [0] * 25
        for x in range(5):
            for y in range(5):
                lane = x + 5 * y
                rotated[y + 5 * ((2 * x + 3 * y) % 5)] = _rotl(state[lane], _KECCAK_ROTATIONS[lane])
        for x in range(5):
            for y in range(5):
                lane = x + 5 * y
                neighbour = rotated[(x + 1) % 5 + 5 * y]
                state[lane] = (
                    rotated[lane] ^ (~neighbour & rotated[(x + 2) % 5 + 5 * y])
                ) & _MASK64
        state[0] ^= round_constant


def keccak256(data: bytes) -> bytes:
    """Keccak-256: the Ethereum hash, not FIPS-202 SHA3-256."""
    padded = bytearray(data)
    padded.append(0x01)
    padded.extend(b"\x00" * (-len(padded) % _KECCAK_RATE))
    padded[-1] |= 0x80
    state = [0] * 25
    for offset in range(0, len(padded), _KECCAK_RATE):
        block = padded[offset : offset + _KECCAK_RATE]
        for lane in range(_KECCAK_RATE // 8):
            state[lane] ^= int.from_bytes(block[lane * 8 : lane * 8 + 8], "little")
        _keccak_f(state)
    return b"".join(lane.to_bytes(8, "little") for lane in state)[:32]


_FIELD: Final = 2**256 - 2**32 - 977
_ORDER: Final = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_GENERATOR_X: Final = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
_GENERATOR_Y: Final = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8

_Point = tuple[int, int] | None
"""An affine point, or ``None`` for the point at infinity."""

_GENERATOR: Final[_Point] = (_GENERATOR_X, _GENERATOR_Y)


def _point_add(left: _Point, right: _Point) -> _Point:
    """The affine group law; secp256k1 has prime order, so no cofactor handling."""
    if left is None:
        return right
    if right is None:
        return left
    x1, y1 = left
    x2, y2 = right
    if x1 == x2:
        if (y1 + y2) % _FIELD == 0 or y1 == 0:
            return None
        slope = 3 * x1 * x1 * pow(2 * y1, -1, _FIELD) % _FIELD
    else:
        slope = (y2 - y1) * pow(x2 - x1, -1, _FIELD) % _FIELD
    x3 = (slope * slope - x1 - x2) % _FIELD
    return (x3, (slope * (x1 - x3) - y1) % _FIELD)


def _point_mul(scalar: int, point: _Point) -> _Point:
    """Double-and-add multiplication; ``scalar`` is taken modulo the group order."""
    result: _Point = None
    addend = point
    scalar %= _ORDER
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _lift_x(x: int, odd: bool) -> _Point:
    """The curve point with ``x`` whose ``y`` has the requested parity, if any."""
    if not 0 <= x < _FIELD:
        return None
    square = (x * x * x + 7) % _FIELD
    y = pow(square, (_FIELD + 1) // 4, _FIELD)
    if y * y % _FIELD != square:
        return None
    return (x, y if (y & 1) == int(odd) else _FIELD - y)


def parse_private_key(text: str) -> int:
    """Read a 32-byte hex private key, with or without a ``0x`` prefix."""
    cleaned = text.strip().lower()
    if cleaned.startswith("0x"):
        cleaned = cleaned[2:]
    if len(cleaned) != 64 or any(character not in "0123456789abcdef" for character in cleaned):
        raise EVMError("an Ethereum private key must be 32 bytes of hex")
    value = int(cleaned, 16)
    if not 0 < value < _ORDER:
        raise EVMError("the Ethereum private key is not a secp256k1 scalar")
    return value


def public_key(private_key: int) -> bytes:
    """The 64-byte uncompressed public key (``x || y``) for ``private_key``."""
    point = _point_mul(private_key, _GENERATOR)
    if point is None:
        raise EVMError("the Ethereum private key has no public key")
    return point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def address_from_public_key(encoded: bytes) -> str:
    """The lowercase ``0x`` address of a 64-byte public key."""
    if len(encoded) != 64:
        raise EVMError("an uncompressed secp256k1 public key is 64 bytes")
    return "0x" + keccak256(encoded)[12:].hex()


def eth_address(private_key: int) -> str:
    """The lowercase ``0x`` address controlled by ``private_key``."""
    return address_from_public_key(public_key(private_key))


def _deterministic_nonces(private_key: int, digest: bytes) -> list[int]:
    """RFC 6979 section 3.2 nonces for secp256k1 with HMAC-SHA256.

    A deterministic nonce is what keeps one bad random source from leaking the
    signing key, and it makes a signature reproducible for the same key and
    digest -- both are properties the tests rely on.
    """
    key = b"\x00" * 32
    value = b"\x01" * 32
    seed = private_key.to_bytes(32, "big") + (int.from_bytes(digest, "big") % _ORDER).to_bytes(
        32, "big"
    )
    key = hmac.new(key, value + b"\x00" + seed, sha256).digest()
    value = hmac.new(key, value, sha256).digest()
    key = hmac.new(key, value + b"\x01" + seed, sha256).digest()
    value = hmac.new(key, value, sha256).digest()
    nonces: list[int] = []
    while len(nonces) < 8:
        value = hmac.new(key, value, sha256).digest()
        candidate = int.from_bytes(value, "big")
        if 0 < candidate < _ORDER:
            nonces.append(candidate)
        key = hmac.new(key, value + b"\x00", sha256).digest()
        value = hmac.new(key, value, sha256).digest()
    return nonces


def sign_digest(private_key: int, digest: bytes) -> tuple[int, int, int]:
    """Sign a 32-byte digest, returning ``(r, s, recovery_parity)``.

    ``s`` is normalised to the lower half of the group order, as Ethereum requires,
    and the parity is flipped with it so recovery still lands on the signing key.
    """
    if not 0 < private_key < _ORDER:
        raise EVMError("the Ethereum private key is not a secp256k1 scalar")
    if len(digest) != 32:
        raise EVMError("an Ethereum signature covers a 32-byte digest")
    z = int.from_bytes(digest, "big")
    for nonce in _deterministic_nonces(private_key, digest):
        point = _point_mul(nonce, _GENERATOR)
        if point is None:
            continue
        x, y = point
        r = x % _ORDER
        if r == 0:
            continue
        if x >= _ORDER:  # pragma: no cover - probability below 2**-127
            raise EVMError("this nonce produces an r that no Ethereum v can encode")
        s = pow(nonce, -1, _ORDER) * (z + r * private_key) % _ORDER
        if s == 0:
            continue
        parity = y & 1
        if s > _ORDER // 2:
            s = _ORDER - s
            parity ^= 1
        return r, s, parity
    raise EVMError("no usable signing nonce")  # pragma: no cover - unreachable


def recover_address(digest: bytes, r: int, s: int, parity: int) -> str:
    """The address that produced ``(r, s, parity)`` over ``digest``.

    Every signature this module makes is passed through here before it is
    broadcast: a signature that does not recover the signing key is not sent.
    """
    if not (0 < r < _ORDER and 0 < s < _ORDER):
        raise EVMError("the Ethereum signature has a scalar outside the group order")
    if parity not in (0, 1):
        raise EVMError("the Ethereum signature's recovery parity must be 0 or 1")
    point = _lift_x(r, bool(parity))
    if point is None:
        raise EVMError("the Ethereum signature's r is not the x of a curve point")
    z = int.from_bytes(digest, "big") % _ORDER
    recovered = _point_mul(
        pow(r, -1, _ORDER), _point_add(_point_mul(s, point), _point_mul(-z, _GENERATOR))
    )
    if recovered is None:
        raise EVMError("the Ethereum signature recovers the point at infinity")
    return address_from_public_key(
        recovered[0].to_bytes(32, "big") + recovered[1].to_bytes(32, "big")
    )


def _length_prefix(length: int, offset: int) -> bytes:
    if length < 56:
        return bytes([offset + length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(encoded)]) + encoded


def _rlp_bytes(payload: bytes) -> bytes:
    if len(payload) == 1 and payload[0] < 0x80:
        return payload
    return _length_prefix(len(payload), 0x80) + payload


def rlp_encode(item: object) -> bytes:
    """Canonical RLP for ``bytes``, non-negative ``int`` and ``list``/``tuple``."""
    if isinstance(item, (bytes, bytearray)):
        return _rlp_bytes(bytes(item))
    if isinstance(item, bool):
        raise EVMError("RLP cannot encode a boolean")
    if isinstance(item, int):
        if item < 0:
            raise EVMError("RLP cannot encode a negative integer")
        if item > MAX_UINT256:
            raise EVMError("RLP cannot encode an integer wider than 256 bits")
        return _rlp_bytes(item.to_bytes((item.bit_length() + 7) // 8, "big"))
    if isinstance(item, (list, tuple)):
        payload = b"".join(rlp_encode(child) for child in item)
        return _length_prefix(len(payload), 0xC0) + payload
    raise EVMError(f"RLP cannot encode {type(item).__name__}")


@dataclass(frozen=True, slots=True)
class LegacyTransaction:
    """One EIP-155 transaction before signing.

    The bridge only ever calls a contract it already knows, so ``to`` is required:
    there is no contract-creation path here to get wrong.
    """

    chain_id: int
    nonce: int
    gas_price: int
    gas: int
    to: str
    value: int = 0
    data: bytes = b""

    def fields(self) -> tuple[object, ...]:
        """The six fields that are signed, after validation."""
        if not 1 <= self.chain_id <= MAX_UINT256:
            raise EVMError("the chain id must be a positive 256-bit integer")
        if not 0 <= self.nonce <= MAX_UINT256:
            raise EVMError("the nonce must be a non-negative 256-bit integer")
        if not 0 <= self.gas_price <= MAX_UINT256:
            raise EVMError("the gas price must be a non-negative 256-bit integer")
        if not 1 <= self.gas <= MAX_UINT256:
            raise EVMError("the gas limit must be a positive 256-bit integer")
        if not 0 <= self.value <= MAX_UINT256:
            raise EVMError("the value must be a non-negative 256-bit integer")
        if not ADDRESS_PATTERN.fullmatch(self.to):
            raise EVMError(f"{self.to!r} is not a 0x-prefixed 20-byte address")
        return (
            self.nonce,
            self.gas_price,
            self.gas,
            bytes.fromhex(self.to[2:]),
            self.value,
            self.data,
        )


@dataclass(frozen=True, slots=True)
class SignedTransaction:
    """A signed transaction: the bytes to broadcast and the hash they must have."""

    raw: str
    """``0x``-prefixed signed bytes, ready for ``eth_sendRawTransaction``."""

    hash: str
    """``0x``-prefixed Keccak hash of ``raw``; what the endpoint must report back."""


def signing_payload(transaction: LegacyTransaction) -> bytes:
    """The EIP-155 signing payload: ``rlp(fields || chain_id || 0 || 0)``."""
    return rlp_encode([*transaction.fields(), transaction.chain_id, 0, 0])


def sign_legacy(transaction: LegacyTransaction, private_key: int) -> SignedTransaction:
    """Sign an EIP-155 transaction, checking that it recovers its own sender."""
    fields = transaction.fields()
    digest = keccak256(signing_payload(transaction))
    r, s, parity = sign_digest(private_key, digest)
    v = parity + 35 + 2 * transaction.chain_id
    raw = rlp_encode([*fields, v, r, s])
    expected = eth_address(private_key)
    if recover_address(digest, r, s, parity) != expected:
        raise EVMError(  # pragma: no cover - reaching this means the code is broken
            f"the signature does not recover {expected}; refusing to broadcast it"
        )
    return SignedTransaction(raw="0x" + raw.hex(), hash="0x" + keccak256(raw).hex())


def transaction_hash(raw: str) -> str:
    """The Keccak hash of raw transaction bytes, so a caller can check what it sent."""
    try:
        encoded = bytes.fromhex(raw.removeprefix("0x"))
    except ValueError:
        raise EVMError("a raw transaction must be hexadecimal") from None
    return "0x" + keccak256(encoded).hex()


__all__ = [
    "MAX_UINT256",
    "EVMError",
    "LegacyTransaction",
    "SignedTransaction",
    "address_from_public_key",
    "eth_address",
    "keccak256",
    "parse_private_key",
    "public_key",
    "recover_address",
    "rlp_encode",
    "sign_digest",
    "sign_legacy",
    "signing_payload",
    "transaction_hash",
]
