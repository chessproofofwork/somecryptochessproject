"""``sccp devnet`` commands: a whole network in one process."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from sccp.devnet import run_devnet

from ._apps import devnet_app
from ._support import _echo_json, _fail, _options, _run


@devnet_app.command("up")
def devnet_up(
    ctx: typer.Context,
    miners: Annotated[
        int,
        typer.Option("--miners", help="How many miners to run (at least two)."),
    ] = 4,
    blocks: Annotated[
        int,
        typer.Option("--blocks", help="Chain height the devnet must reach."),
    ] = 10,
    genesis: Annotated[
        Path | None,
        typer.Option("--genesis", help="Genesis document override (tests)."),
    ] = None,
    engines: Annotated[
        str,
        typer.Option("--engines", help="Engine set to play with (only mock is supported)."),
    ] = "mock",
) -> None:
    """Run a full network in-process and report what it produced."""
    requested = _options(ctx).network
    if requested is not None and requested != "devnet":
        _fail(f"devnet up only runs the devnet network, not {requested!r}", code=2)
    if engines != "mock":
        _fail(f"devnet up only supports --engines mock, not {engines!r}", code=2)
    summary = _run(
        lambda: run_devnet(
            miners=miners,
            blocks=blocks,
            genesis_path=str(genesis) if genesis is not None else None,
        )
    )
    if _options(ctx).json_output:
        _echo_json(summary.as_dict())
        return
    typer.echo(f"devnet up: height {summary.height} after {summary.seconds:.3f}s")
    typer.echo(f"tip: {summary.tip_hash}")
    typer.echo(f"genesis: {summary.genesis_hash}")
    typer.echo(
        f"epochs: {', '.join(str(epoch) for epoch in summary.epochs) or 'none'}; "
        f"{len(summary.matches)} matches; {len(summary.proofs)} proofs mined"
    )
    for address, balance in summary.balances.items():
        typer.echo(f"  {address} {balance / 100_000_000:.8f}")
