"""``sccp`` command line interface.

The CLI exposes the wallet and keyfile tools, offline ``verify pgn`` and
``verify proof`` checks, the matchmaking relay, the node (``node run``), the
unattended miner (``miner run``, ``miner register``, ``miner availability``,
``miner reveal``), the read-only chain commands, the testnet faucet, the
one-command devnet, the on-chain DEX and the ETH/ZQWX bridge. Every command is a
thin wrapper over a library call so the same behaviour is testable in-process.

Global options may be passed before or after the subcommand; an explicitly
passed ``--network`` always wins over ``SCCP_NETWORK``, and both win over the
default of ``testnet``.

Commands live one module per sub-app; this module owns the root callback and
re-exports :data:`app` for the ``sccp`` console script.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from sccp import version as version_module
from sccp.config import get_network
from sccp.errors import SccpError

from . import (  # noqa: F401  (the import itself registers each sub-app's commands)
    bridge,
    chain,
    devnet,
    dex,
    faucet,
    matchmaker,
    miner,
    node,
    token,
    verify,
    wallet,
    witness,
)
from ._apps import app
from ._support import PASSPHRASE_ENV, GlobalOptions, _fail, _version_callback

__all__ = ["PASSPHRASE_ENV", "app", "main"]


@app.callback()
def main(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Network id: mainnet, testnet or devnet."),
    ] = None,
    data_dir: Annotated[
        Path,
        typer.Option("--data-dir", help="Directory for chain and wallet data."),
    ] = Path("./data"),
    passphrase_file: Annotated[
        Path | None,
        typer.Option(
            "--passphrase-file",
            help=(
                "File holding the wallet passphrase (mode 0600, first line used). "
                "Preferred over SCCP_WALLET_PASSPHRASE, which every child process "
                "inherits."
            ),
        ),
    ] = None,
    log_level: Annotated[
        str,
        typer.Option("--log-level", help="Logging verbosity (info, debug, ...)."),
    ] = "info",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print machine-readable JSON."),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show the package and protocol version, then exit.",
        ),
    ] = False,
) -> None:
    """Shared setup: verify the chess library, validate the network, store options."""
    version_module.verify_chess_version()
    if network is not None:
        try:
            get_network(network)
        except SccpError as exc:
            _fail(str(exc), code=2)
    ctx.obj = GlobalOptions(
        network=network,
        data_dir=data_dir,
        passphrase_file=passphrase_file,
        json_output=json_output,
    )


if __name__ == "__main__":  # pragma: no cover - console-script parity
    app()
