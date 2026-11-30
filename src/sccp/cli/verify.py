"""``sccp verify`` commands: offline PGN and proof checks."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Annotated

import typer

from sccp.chess.openings import load_book
from sccp.chess.pgn import GameResult, validate_pgn_file
from sccp.protocol.drand import QUICKNET_VERIFIER
from sccp.protocol.models import WinProof
from sccp.protocol.verification import (
    ProofContext,
    context_from_document,
    verify_win_proof,
)

from ._apps import verify_app
from ._support import _echo_json, _fail, _options, _read_json, _resolve_network, _run


@verify_app.command("pgn")
def verify_pgn(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="PGN file to verify.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network whose game domain the hash uses."),
    ] = None,
    require_win: Annotated[
        bool,
        typer.Option("--require-win", help="Apply the win-proof rules (decisive, min_plies)."),
    ] = False,
) -> None:
    """Replay a PGN, check its headers and print its canonical game hash."""
    params = _resolve_network(ctx, network)
    parsed = _run(lambda: validate_pgn_file(file, params=params, require_win=require_win))
    winner = None
    if parsed.winner is not None:
        winner = "white" if parsed.winner is GameResult.WHITE else "black"
    payload = {
        "game_hash": parsed.game_hash,
        "result": parsed.result.value,
        "termination": parsed.termination.value,
        "plies": parsed.plies,
        "winner": winner,
        "opening_id": int(parsed.tags["OpeningID"]),
        "match_id": parsed.tags["MatchID"],
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"game hash: {payload['game_hash']}")
    typer.echo(f"result: {payload['result']} ({payload['termination']}, {payload['plies']} plies)")
    typer.echo(f"match: {payload['match_id']} opening {payload['opening_id']}")


@verify_app.command("proof")
def verify_proof(
    ctx: typer.Context,
    file: Annotated[Path, typer.Argument(help="WinProof JSON file to verify.")],
    context: Annotated[
        Path,
        typer.Option(
            "--context",
            help="Public verification context JSON (beacon, roster, keys).",
        ),
    ],
    book_path: Annotated[
        Path | None,
        typer.Option("--book", help="Opening book JSON override for the context."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network to verify against."),
    ] = None,
) -> None:
    """Verify a win proof offline against a public context document."""
    params = _resolve_network(ctx, network)
    proof_document = _read_json(file)
    context_document = _read_json(context)
    book = None
    if book_path is not None:
        book = _run(lambda: load_book(params.book_version, book_path))
    try:
        proof = WinProof.model_validate(proof_document)
    except ValueError as exc:
        _fail(f"{file} is not a valid win proof: {exc}")
    if not isinstance(context_document, Mapping):
        _fail(f"{context} must contain a JSON object")
    verification_context: ProofContext = _run(
        lambda: context_from_document(
            context_document,
            params=params,
            book=book,
            # quicknet is the only drand chain this build pins, so a
            # `drand_used = 1` beacon is checked against that key offline; a
            # beacon with `drand_used = 0` never calls it (PROTOCOL.md section 6).
            drand_verifier=QUICKNET_VERIFIER,
        )
    )
    verified = _run(lambda: verify_win_proof(proof, verification_context))
    payload = {
        "proof_id": verified.proof.proof_id,
        "game_hash": verified.proof.game_hash,
        "match_id": verified.proof.match_id,
        "winner": verified.proof.winner,
        "winner_seat": verified.proof.winner_seat,
        "result": verified.proof.result,
        "termination": verified.proof.termination,
        "plies": verified.proof.plies,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"proof: {payload['proof_id']}")
    typer.echo(f"game: {payload['game_hash']}")
    typer.echo(
        f"winner: {payload['winner']} ({payload['winner_seat']}, "
        f"{payload['result']} by {payload['termination']}, {payload['plies']} plies)"
    )
