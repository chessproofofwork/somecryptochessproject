"""The bundled drand verifier, pinned to real quicknet output.

The vectors are quicknet rounds fetched from
``https://api.drand.sh/52db9ba7.../public/<n>``. For an unchained scheme drand
publishes ``randomness = SHA256(signature)``, so each row is checked against its
own randomness before the pairing runs: a hand-written fixture cannot pass that
step, and the test would notice a pinned key that no longer matches the chain.
"""

from __future__ import annotations

import hashlib
import sys

import pytest

from sccp.config import MAINNET
from sccp.errors import BeaconError, DrandUnavailableError
from sccp.protocol import drand
from sccp.protocol.beacon import (
    DRAND_QUICKNET_GENESIS_TIME,
    DRAND_QUICKNET_PERIOD_SECONDS,
    DRAND_SIGNATURE_BYTES,
    compute_beacon,
    verify_beacon,
)
from sccp.protocol.drand import (
    QUICKNET_CHAIN_HASH,
    QUICKNET_PUBLIC_KEY,
    QUICKNET_PUBLIC_KEY_BYTES,
    QUICKNET_SCHEME_ID,
    QUICKNET_VERIFIER,
)

# (round, randomness, signature) as published by the quicknet API.
QUICKNET_ROUNDS = (
    (
        1,
        "1466a6cd24e327188770752f6134001c64d6efcc590ccc26b721611ad96f165a",
        "b55e7cb2d5c613ee0b2e28d6750aabbb78c39dcc96bd9d38c2c2e12198df9557"
        "1de8e8e402a0cc48871c7089a2b3af4b",
    ),
    (
        2,
        "5782d6987841c654515a0e72b2d1ebb4e741234042c37cb19608ae50d93fb60c",
        "b6b6a585449b66eb12e875b64fcbab3799861a00e4dbf092d99e969a5eac57dd"
        "3f798acf61e705fe4f093db926626807",
    ),
    (
        1000,
        "fe290beca10872ef2fb164d2aa4442de4566183ec51c56ff3cd603d930e54fdd",
        "b44679b9a59af2ec876b1a6b1ad52ea9b1615fc3982b19576350f93447cb1125"
        "e342b73a8dd2bacbe47e4b6b63ed5e39",
    ),
    (
        1234567,
        "35a5a09c9d09f40abd925d5f136ee2222229270da354b244c3da8f9dd3fd64bd",
        "8068f47bd33833955d4d98d9db1974f3865da6aa9acce5200ae26f8b196f16f6"
        "2d95e6393382321b2a415300ddf43503",
    ),
)
ROUND_ONE_SIGNATURE = QUICKNET_ROUNDS[0][2]
BLOCK_HASH = "ab" * 32
_BACKEND_MODULES = (
    "py_ecc.bls.g2_primitives",
    "py_ecc.bls.hash_to_curve",
    "py_ecc.bls.point_compression",
    "py_ecc.bls.typing",
    "py_ecc.fields",
    "py_ecc.optimized_bls12_381",
)


def test_the_pinned_verifier_is_mainnet_quicknet() -> None:
    """The key a verifier uses is the chain the mainnet policy names."""
    assert MAINNET.drand_chain == "quicknet"
    assert MAINNET.drand_period_seconds == DRAND_QUICKNET_PERIOD_SECONDS
    assert MAINNET.drand_genesis_time == DRAND_QUICKNET_GENESIS_TIME
    # The values from GET /{chain-hash}/info: round 1 was sealed at this second.
    assert DRAND_QUICKNET_GENESIS_TIME == 1692803367
    assert QUICKNET_VERIFIER.chain_hash == QUICKNET_CHAIN_HASH
    assert QUICKNET_VERIFIER.public_key == QUICKNET_PUBLIC_KEY
    assert len(bytes.fromhex(QUICKNET_CHAIN_HASH)) == 32
    assert len(bytes.fromhex(QUICKNET_PUBLIC_KEY)) == QUICKNET_PUBLIC_KEY_BYTES == 96
    assert QUICKNET_SCHEME_ID == "bls-unchained-g1-rfc9380"
    assert "52db9ba70e0cc0f6" in repr(QUICKNET_VERIFIER)


@pytest.mark.parametrize(("round_number", "randomness", "signature"), QUICKNET_ROUNDS)
def test_a_real_quicknet_round_verifies(round_number: int, randomness: str, signature: str) -> None:
    assert hashlib.sha256(bytes.fromhex(signature)).hexdigest() == randomness
    assert QUICKNET_VERIFIER(round_number, signature) is True


def test_a_signature_is_bound_to_its_round() -> None:
    assert QUICKNET_VERIFIER(2, ROUND_ONE_SIGNATURE) is False
    assert QUICKNET_VERIFIER(1, QUICKNET_ROUNDS[1][2]) is False


def test_a_signature_under_another_key_is_rejected() -> None:
    """A well-formed signature by a different key must not pass.

    ``e(sig, G2) == e(H(m), pk)`` would accept any round if the verifier only
    checked that both sides were group elements; this pins the key half.
    """
    from py_ecc.bls.hash_to_curve import hash_to_G1
    from py_ecc.bls.point_compression import compress_G1

    # ``py_ecc``'s own types do not re-export the group operations the forgery
    # needs, and ``hash_to_G1`` wants its concrete hash type rather than
    # ``hashlib``'s. This test is about the verifier, not about py_ecc's stubs.
    from py_ecc.optimized_bls12_381 import multiply  # type: ignore[attr-defined]

    message = hashlib.sha256((1).to_bytes(8, "big")).digest()
    point = hash_to_G1(message, drand.QUICKNET_DST, hashlib.sha256)  # type: ignore[arg-type]
    forged = compress_G1(multiply(point, 12345))
    signature = int(forged).to_bytes(DRAND_SIGNATURE_BYTES, "big").hex()

    assert QUICKNET_VERIFIER(1, signature) is False


@pytest.mark.parametrize("round_number", [0, -1, 2**64, True, 1.0, "1", None])
def test_a_bad_round_is_rejected(round_number: object) -> None:
    assert QUICKNET_VERIFIER(round_number, ROUND_ONE_SIGNATURE) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "signature",
    [
        "",
        "00",
        "zz" * 48,
        "b5" * 47,  # too short
        "b5" * 49,  # too long
        "cd" * 48,  # 48 bytes, but not a curve point
        None,
        123,
    ],
)
def test_a_bad_signature_is_rejected(signature: object) -> None:
    assert QUICKNET_VERIFIER(1, signature) is False  # type: ignore[arg-type]


def test_a_signature_outside_the_prime_order_subgroup_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The subgroup check is what stops a small-order point from being compared.

    No such point is shipped as a vector -- it cannot be produced without the
    cofactor arithmetic -- so the check itself is stubbed out for this test.
    """
    import py_ecc.bls.g2_primitives as primitives

    monkeypatch.setattr(primitives, "subgroup_check", lambda point: False)

    assert QUICKNET_VERIFIER(1, ROUND_ONE_SIGNATURE) is False


def test_a_drand_beacon_verifies_only_with_the_pinned_verifier() -> None:
    beacon = compute_beacon(
        network="devnet",
        epoch=3,
        block_hash=BLOCK_HASH,
        reveals=(),
        drand_round=1,
        drand_signature=ROUND_ONE_SIGNATURE,
    )
    with pytest.raises(BeaconError, match="pinned verifier"):
        verify_beacon(beacon)

    verify_beacon(beacon, drand_verifier=QUICKNET_VERIFIER, expected_round=1)

    with pytest.raises(BeaconError, match="expected 2"):
        verify_beacon(beacon, drand_verifier=QUICKNET_VERIFIER, expected_round=2)
    with pytest.raises(BeaconError, match="does not verify"):
        verify_beacon(beacon, drand_verifier=lambda round_number, signature: False)

    wrong_signature = beacon.model_copy(update={"drand_signature": "00" * 48})
    with pytest.raises(BeaconError, match="does not verify"):
        verify_beacon(wrong_signature, drand_verifier=QUICKNET_VERIFIER)


def test_a_beacon_without_drand_never_loads_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _BACKEND_MODULES:
        monkeypatch.setitem(sys.modules, name, None)

    beacon = compute_beacon(network="devnet", epoch=3, block_hash=BLOCK_HASH, reveals=())
    verify_beacon(beacon)


def test_a_missing_backend_is_an_installation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broken install must not be reported as a forged beacon."""
    for name in _BACKEND_MODULES:
        monkeypatch.setitem(sys.modules, name, None)

    with pytest.raises(DrandUnavailableError, match="py_ecc"):
        QUICKNET_VERIFIER(1, ROUND_ONE_SIGNATURE)
