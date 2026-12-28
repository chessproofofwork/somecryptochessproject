"""The size budget of PROTOCOL.md section 12.5, measured rather than estimated.

The largest transaction the protocol can produce is a 400-ply `timeout_claim` on
a 400-ply mainnet game: a certificate, the claimant's last move, a full
`CLOCK_EVIDENCE_PLIES` receipt window with a three-witness hybrid checkpoint, and
the claim itself. This test builds exactly that and asserts it fits, so a future
field or signature cannot quietly reintroduce the overflow.
"""

from __future__ import annotations

import pytest

from sccp.chain.mempool import proof_size
from sccp.chain.tx import tx_size
from sccp.config import (
    BLOCK_ENVELOPE_BYTES,
    CLOCK_EVIDENCE_PLIES,
    MAINNET,
    NETWORKS,
    PROOF_ENVELOPE_BYTES,
    PROOF_HYBRID_SIGNATURES,
)
from sccp.crypto.address import encode_address
from sccp.crypto.pq import HYBRID_SIGNATURE_SIZE, HybridKeypair, hybrid_keypair_from_seed
from sccp.errors import ProofVerificationError
from sccp.protocol.clocks import (
    FIXED_TIME_CONTROL,
    build_checkpoint,
    build_clock_evidence,
    sign_move,
)
from sccp.protocol.commitments import clock_root
from sccp.protocol.models import (
    ClockEvidence,
    FlagReceipt,
    MatchCertificate,
    Matchup,
    MoveReceipt,
    OpeningRef,
    SignedMove,
    TimeoutClaim,
    Transaction,
    TxType,
)
from sccp.protocol.transcript import create_certificate, sign_certificate
from sccp.protocol.verification import ProofFailure, verify_win_proof
from sccp.serialization import Domain, domain_hex

PLIES = MAINNET.max_plies
MATCH_ID = "49e2b53a34307bb42d95c210b5756a71b877243c54f4306e886e3eff0d5d0f6e"
OPENING = ["e4", "e5", "Nf3", "Nc6"]


Claim = tuple[
    Transaction,
    ClockEvidence,
    tuple[MoveReceipt, ...],
    FlagReceipt,
    tuple[tuple[str, HybridKeypair], ...],
    MatchCertificate,
]
"""The parts of the largest transaction, so a test can rebuild it with one change."""


def _claim() -> Claim:
    network = MAINNET.network_id
    white = hybrid_keypair_from_seed(b"\x01" * 32)
    black = hybrid_keypair_from_seed(b"\x02" * 32)
    seats = {
        "white": encode_address(white.public_key_bytes, MAINNET),
        "black": encode_address(black.public_key_bytes, MAINNET),
    }
    witnesses = tuple(
        (
            encode_address(
                hybrid_keypair_from_seed(bytes([10 + index]) * 32).public_key_bytes, MAINNET
            ),
            hybrid_keypair_from_seed(bytes([10 + index]) * 32),
        )
        for index in range(3)
    )

    matchup = Matchup(
        network=network,
        match_id=MATCH_ID,
        epoch=3,
        round=0,
        white=seats["white"],
        black=seats["black"],
    )
    opening = OpeningRef(
        book_version="v1",
        line_id=0,
        hash=domain_hex(Domain.OPENING, {"book_version": "v1", "line_id": 0, "moves": OPENING}),
        moves=tuple(OPENING),
    )
    certificate = create_certificate(
        matchup, opening, engine_white="mock-v1", engine_black="mock-v1"
    )
    certificate = sign_certificate(certificate, "white", white)
    certificate = sign_certificate(certificate, "black", black)

    receipts = tuple(
        MoveReceipt(
            match_id=MATCH_ID,
            ply=ply,
            seat=seats["white"] if ply % 2 == 0 else seats["black"],
            san="Nf3",
            received_at_ms=1_000_000 + ply * 4_000,
            white_ms=600_000 - ply * 1_000,
            black_ms=600_000 - ply * 1_000,
        )
        for ply in range(len(OPENING), PLIES)
    )
    final = FlagReceipt(
        match_id=MATCH_ID,
        ply=PLIES,
        seat=seats["black"],
        received_at_ms=1_000_000 + PLIES * 4_000,
        white_ms=1_000,
        black_ms=0,
    )
    evidence = build_clock_evidence(
        network=network,
        time_control=FIXED_TIME_CONTROL,
        receipts=receipts,
        final=final,
        signers=witnesses,
    )
    last_move = sign_move(
        SignedMove(
            network=network,
            match_id=MATCH_ID,
            seat=seats["white"],
            ply=PLIES - 1,
            san="Nf3",
            signature="00" * 64,
        ),
        white,
    )
    claim = TimeoutClaim(
        network=network,
        match_id=MATCH_ID,
        certificate=certificate,
        last_move=last_move,
        clock_evidence=evidence,
    )
    return (
        Transaction(
            network=network,
            type=TxType.TIMEOUT_CLAIM,
            sender=seats["white"],
            nonce=0,
            fee=MAINNET.min_fee,
            payload=claim.model_dump(mode="json"),
        ),
        evidence,
        receipts,
        final,
        witnesses,
        certificate,
    )


def test_the_largest_transaction_fits_the_cap() -> None:
    tx, evidence, _receipts, _final, _witnesses, _certificate = _claim()
    assert len(evidence.receipts) == CLOCK_EVIDENCE_PLIES
    size = tx_size(tx)
    assert size < MAINNET.max_tx_bytes, (
        f"the largest timeout_claim is {size} bytes, cap is {MAINNET.max_tx_bytes}"
    )
    # Room for a larger quorum or window without another consensus change.
    assert MAINNET.max_tx_bytes - size > 32_768


def test_an_unwindowed_claim_would_overflow() -> None:
    """The window is not cosmetic: the full receipt list does not fit."""
    tx, _evidence, receipts, final, witnesses, certificate = _claim()
    wide = ClockEvidence(
        time_control=FIXED_TIME_CONTROL,
        final=final,
        receipts=receipts,
        checkpoint=build_checkpoint(
            network=MAINNET.network_id,
            kind="clock",
            match_id=MATCH_ID,
            ply=final.ply,
            root=clock_root(MAINNET.network_id, receipts, final),
            signers=witnesses,
        ),
    )
    claim = TimeoutClaim.model_validate(tx.payload)
    wide_tx = tx.model_copy(
        update={
            "payload": claim.model_copy(update={"clock_evidence": wide}).model_dump(mode="json")
        }
    )
    assert len(receipts) > CLOCK_EVIDENCE_PLIES
    assert tx_size(wide_tx) > 65_536
    assert certificate.match_id == MATCH_ID


def test_the_proof_envelope_is_measured_not_assumed(signed_match) -> None:
    """``PROOF_ENVELOPE_BYTES`` is the invariant's arithmetic, so measure it.

    A proof is its PGN plus four hex-encoded hybrid signatures and the fields
    around them; the config refuses a PGN cap that k_max of those cannot fit in a
    block. This is the same proof the verifier accepts, measured.
    """
    proof = signed_match.proof
    envelope = proof_size(proof) - len(proof.pgn.encode("utf-8"))
    assert PROOF_HYBRID_SIGNATURES == 4
    floor = PROOF_HYBRID_SIGNATURES * 2 * HYBRID_SIGNATURE_SIZE
    assert envelope >= floor, (envelope, floor)
    assert envelope <= PROOF_ENVELOPE_BYTES, (envelope, PROOF_ENVELOPE_BYTES)


def test_the_shipped_networks_can_settle_a_full_quota() -> None:
    """A miner holding k_max largest legal proofs must be able to build."""
    for params in NETWORKS.values():
        quota = params.k_max * (params.max_pgn_bytes + PROOF_ENVELOPE_BYTES)
        assert quota + BLOCK_ENVELOPE_BYTES <= params.max_block_bytes, params.network_id
    # What the old 256 KiB cap needed at mainnet's k_max: 2.8x a 1 MiB block.
    old = MAINNET.k_max * (262_144 + PROOF_ENVELOPE_BYTES) + BLOCK_ENVELOPE_BYTES
    assert old > 2 * MAINNET.max_block_bytes


def test_a_padded_transcript_is_refused_rather_than_paid_for(signed_match) -> None:
    """The PGN cap alone could not bound a proof: comments are unhashed.

    A comment fits under any cap the quota allows and ``chess.pgn`` parses it, so
    the grammar refuses one outright and the canonical-transcript rule stops
    anything else (whitespace, header order) from growing a proof without
    changing a single hash. Without them, k_max proofs of the old cap were 2.8 MB.
    """
    proof = signed_match.proof
    padding = "{" + "x" * 4_000 + "} "
    padded = proof.model_copy(update={"pgn": proof.pgn.replace("1. ", padding + "1. ", 1)})
    assert proof_size(padded) - proof_size(proof) >= 4_000
    assert len(padded.pgn.encode("utf-8")) < signed_match.params.max_pgn_bytes
    with pytest.raises(ProofVerificationError) as caught:
        verify_win_proof(padded, signed_match.context)
    assert caught.value.reason is ProofFailure.PGN
    assert "comments are not allowed" in str(caught.value)
