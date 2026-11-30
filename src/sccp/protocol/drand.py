"""Pinned drand ``quicknet`` verifier: BLS12-381 signatures, checked offline.

The ``quicknet`` beacon publishes one BLS12-381 signature every three seconds
under the scheme ``bls-unchained-g1-rfc9380``: signatures are 48-byte G1 points,
the public key is a 96-byte G2 point, and the signed message is
``SHA256(u64(round))`` -- drand hashes the round before RFC 9380 hash-to-curve
with the ``..._SSWU_RO_NUL_`` domain separation tag. Nothing about the round is
random: a signature is a deterministic function of the round and the key, so a
verifier needs no network and no previous signature.

The chain key is pinned here, not fetched at run time. These are the ``hash``
and ``public_key`` fields of ``GET https://api.drand.sh/<hash>/info``::

    chain hash  52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971
    public key  83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c
                8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb
                5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a

Verification is fail-closed. A round that is not a positive 64-bit integer, a
signature that is not 96 hex characters, a point that is off the curve or
outside the prime-order subgroup, or a signature for another round or another
key all return ``False``; :func:`sccp.protocol.beacon.verify_beacon` turns that
into a :class:`~sccp.errors.BeaconError`. Only a missing BLS backend raises
(:class:`~sccp.errors.DrandUnavailableError`), because that is a broken
installation rather than a verdict about a beacon.

Bundling the verifier is not the same as using drand. ``chain/block.py``
computes ``epoch_beacon`` from commit/reveal reveals and mixes in the signature
only when one is supplied; on a drand network (``NetworkParams.drand_chain``,
quicknet for mainnet and testnet) ``connect_block`` requires it on the block that
opens an epoch and rejects an attestation anywhere else. ``sccp verify proof``
accepts a beacon with no signature on a beacon-only network.
"""

from __future__ import annotations

import hashlib
from typing import Final

from sccp.errors import DrandUnavailableError
from sccp.protocol.beacon import DRAND_SIGNATURE_BYTES

QUICKNET_CHAIN_HASH: Final = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
"""quicknet's chain hash: the key the public API and the beacon id resolve under."""

QUICKNET_PUBLIC_KEY: Final = (
    "83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c"
    "8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb"
    "5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a"
)
"""quicknet's 96-byte compressed G2 public key, as published by ``/info``."""

QUICKNET_SCHEME_ID: Final = "bls-unchained-g1-rfc9380"
"""The signature scheme ``/info`` reports for the pinned key."""

QUICKNET_PUBLIC_KEY_BYTES: Final = 96
"""A G2 point compresses to 96 bytes; the pinned key must decode to exactly that."""

QUICKNET_DST: Final = b"BLS_SIG_BLS12381G1_XMD:SHA-256_SSWU_RO_NUL_"
"""RFC 9380 domain separation tag for the unchained G1 scheme.

The trailing ``NUL_`` tag (no public-key augmentation, no proof of possession)
is what makes a quicknet signature verifiable against the round alone; a
verifier that picked ``POP_`` or ``AUG_`` would reject every real signature.
"""

_U64_MAX: Final = 2**64 - 1
_PUBLIC_KEY: Final = bytes.fromhex(QUICKNET_PUBLIC_KEY)


def _message(round_number: int) -> bytes:
    """``SHA256(u64(round))``: the 32-byte message quicknet signs."""
    return hashlib.sha256(round_number.to_bytes(8, "big")).digest()


def _verify(message: bytes, signature: bytes) -> bool:
    """Check ``e(sig, G2) == e(H(message), pk)`` in one final exponentiation.

    The pinned key is decoded on every call: it is 96 bytes, and keeping it a
    constant rather than a cached point object means a corrupted constant fails
    here instead of being baked into a module-level cache.
    """
    try:
        from py_ecc.bls.g2_primitives import subgroup_check
        from py_ecc.bls.hash_to_curve import hash_to_G1
        from py_ecc.bls.point_compression import decompress_G1, decompress_G2
        from py_ecc.bls.typing import G1Compressed, G2Compressed
        from py_ecc.fields import optimized_bls12_381_FQ12 as FQ12
        from py_ecc.optimized_bls12_381.optimized_curve import G2, neg
        from py_ecc.optimized_bls12_381.optimized_pairing import final_exponentiate, pairing
    except ImportError as exc:  # pragma: no cover - py_ecc is a declared dependency
        raise DrandUnavailableError(
            "drand verification needs the bundled BLS12-381 backend (py_ecc); "
            "reinstall sccp with its declared dependencies"
        ) from exc

    public_key = decompress_G2(
        G2Compressed(
            (
                int.from_bytes(_PUBLIC_KEY[:48], "big"),
                int.from_bytes(_PUBLIC_KEY[48:], "big"),
            )
        )
    )
    signature_point = decompress_G1(G1Compressed(int.from_bytes(signature, "big")))
    if not subgroup_check(signature_point):
        return False
    product = pairing(G2, signature_point, final_exponentiate=False) * pairing(
        neg(public_key),
        # py_ecc annotates the hasher as an instance although it calls it, so the
        # argument is a callable; the runtime contract is the documented one.
        hash_to_G1(message, QUICKNET_DST, hashlib.sha256),  # type: ignore[arg-type]
        final_exponentiate=False,
    )
    return final_exponentiate(product) == FQ12.one()


class QuicknetVerifier:
    """A :class:`~sccp.protocol.beacon.DrandVerifier` pinned to quicknet's key.

    Instances are stateless and interchangeable; :data:`QUICKNET_VERIFIER` is the
    shared one. The class is public so a caller can name the type in its own
    annotations without depending on the singleton.
    """

    __slots__ = ()

    chain_hash: Final = QUICKNET_CHAIN_HASH
    public_key: Final = QUICKNET_PUBLIC_KEY

    def __call__(self, round_number: int, signature: str) -> bool:
        """Whether ``signature`` is quicknet's beacon signature for ``round_number``.

        Malformed input returns ``False``; only a missing BLS backend raises
        :class:`~sccp.errors.DrandUnavailableError`.
        """
        if isinstance(round_number, bool) or not isinstance(round_number, int):
            return False
        if not 0 < round_number <= _U64_MAX:
            return False
        try:
            raw = bytes.fromhex(signature)
        except (TypeError, ValueError):
            return False
        if len(raw) != DRAND_SIGNATURE_BYTES:
            return False
        try:
            return _verify(_message(round_number), raw)
        except (ValueError, AssertionError):
            return False

    def __repr__(self) -> str:
        scheme = QUICKNET_SCHEME_ID
        return f"QuicknetVerifier(chain={QUICKNET_CHAIN_HASH[:16]}..., scheme={scheme!r})"


QUICKNET_VERIFIER: Final = QuicknetVerifier()
"""The pinned verifier: pass it as ``drand_verifier`` to verify a drand beacon."""
