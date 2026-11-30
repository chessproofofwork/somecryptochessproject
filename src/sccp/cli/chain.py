"""``sccp chain`` commands: read the chain stored in ``--data-dir``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from sccp.chain.storage import Storage

from ._apps import chain_app
from ._node_client import _local_node
from ._support import _coins, _echo_json, _fail, _options, _resolve_network


def _bytes(count: int) -> str:
    """A short human-readable byte count."""
    size = float(count)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{count} B"  # pragma: no cover - the loop returns at TiB


@chain_app.command("info")
def chain_info(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Print height, tip, genesis and the current difficulty target."""
    with _local_node(ctx, network) as service:
        status = service.status()
        difficulty = service.difficulty()
    if _options(ctx).json_output:
        _echo_json(
            {
                **status.model_dump(mode="json"),
                "difficulty": difficulty.model_dump(mode="json"),
            }
        )
        return
    typer.echo(f"network: {status.network} (protocol {status.protocol_version})")
    typer.echo(f"height: {status.height}")
    typer.echo(f"tip: {status.tip_hash}")
    typer.echo(f"genesis: {status.genesis_hash}")
    typer.echo(
        f"target: wins_required {difficulty.wins_required}, seal_bits {difficulty.seal_bits} "
        f"(retarget every {difficulty.retarget_interval} blocks)"
    )


@chain_app.command("blocks")
def chain_blocks(
    ctx: typer.Context,
    limit: Annotated[int, typer.Option("--limit", help="How many recent blocks to print.")] = 10,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """List the most recent blocks on the adopted branch."""
    if limit < 1:
        _fail("--limit must be at least 1", code=2)
    with _local_node(ctx, network) as service:
        stored = service.chain.main_chain()[-limit:]
        rows = [
            {
                "height": item.height,
                "hash": item.block_hash,
                "timestamp": item.header.timestamp,
                "epoch": item.header.epoch,
                "transactions": len(item.block.transactions),
                "proofs": len(item.block.proofs),
            }
            for item in stored
        ]
    if _options(ctx).json_output:
        _echo_json(rows)
        return
    for row in rows:
        typer.echo(
            f"{row['height']:>6} {row['hash']} ts={row['timestamp']} epoch={row['epoch']} "
            f"{row['transactions']}tx {row['proofs']}proofs"
        )


@chain_app.command("account")
def chain_account(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Address to inspect.")],
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Print balance, bond, nonce and registration for one address."""
    params = _resolve_network(ctx, network)
    with _local_node(ctx, params.network_id) as service:
        account = service.account(address)
    if _options(ctx).json_output:
        _echo_json(account.model_dump(mode="json"))
        return
    typer.echo(f"{account.address} ({params.network_id})")
    typer.echo(
        f"total {_coins(account.total)}: spendable {_coins(account.balance)}, "
        f"bonded {_coins(account.bonded)}, immature {_coins(account.immature)}"
    )
    typer.echo(f"nonce {account.nonce}")
    if account.registered_until_epoch is not None:
        typer.echo(
            f"registered until epoch {account.registered_until_epoch} "
            f"({account.engine}, {account.endpoint})"
        )
    else:
        typer.echo("not registered")


@chain_app.command("storage")
def chain_storage(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Print how much disk the chain database uses, and what it holds.

    The numbers to watch are ``database`` (the file plus its WAL), ``blocks``
    and ``snapshots``. Block bodies and the PGNs inside them are archival and
    never pruned; state snapshots are a cache and ``sccp chain prune
    --snapshots --keep N`` bounds them.
    """
    params = _resolve_network(ctx, network)
    storage = Storage(_options(ctx).data_dir / "chain.sqlite")
    try:
        storage.bind_network(params)
        stats = storage.stats()
    finally:
        storage.close()
    if _options(ctx).json_output:
        _echo_json(
            {
                "network": params.network_id,
                "path": stats.path,
                "database_bytes": stats.bytes,
                "blocks": stats.blocks,
                "block_bytes": stats.block_bytes,
                "snapshots": stats.snapshots,
                "snapshot_bytes": stats.snapshot_bytes,
                "oldest_snapshot": stats.oldest_snapshot,
                "newest_snapshot": stats.newest_snapshot,
            }
        )
        return
    typer.echo(f"network:        {params.network_id}")
    typer.echo(f"database:       {stats.path} ({_bytes(stats.bytes)})")
    typer.echo(f"blocks:         {stats.blocks} ({_bytes(stats.block_bytes)} of bodies)")
    typer.echo(
        f"snapshots:      {stats.snapshots} ({_bytes(stats.snapshot_bytes)}), "
        f"heights {stats.oldest_snapshot if stats.oldest_snapshot is not None else '-'}"
        f"..{stats.newest_snapshot if stats.newest_snapshot is not None else '-'}"
    )


@chain_app.command("prune")
def chain_prune(
    ctx: typer.Context,
    snapshots: Annotated[
        bool,
        typer.Option(
            "--snapshots",
            help="Prune state snapshots (the only thing this command removes).",
        ),
    ] = False,
    keep: Annotated[int, typer.Option("--keep", help="How many newest snapshots to keep.")] = 2,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Drop old state snapshots, keeping the newest ``--keep``.

    Block bodies and PGNs are not pruned: this node serves history to peers and
    explorers, and a pruned body cannot be fetched back. A snapshot is only a
    restart cache, re-derived from the blocks and checked against the replayed
    state root, so bounding it changes restart time and nothing else.
    """
    if not snapshots:
        _fail(
            "only state snapshots can be pruned; pass --snapshots "
            "(block bodies and PGNs are archival and never removed)",
            code=2,
        )
    if keep < 1:
        _fail("--keep must be at least 1", code=2)
    params = _resolve_network(ctx, network)
    storage = Storage(_options(ctx).data_dir / "chain.sqlite")
    try:
        storage.bind_network(params)
        before = storage.stats()
        removed = storage.prune_snapshots(keep=keep)
        after = storage.stats()
    finally:
        storage.close()
    payload = {
        "network": params.network_id,
        "removed": removed,
        "kept": after.snapshots,
        "bytes_before": before.bytes,
        "bytes_after": after.bytes,
        "snapshot_bytes_before": before.snapshot_bytes,
        "snapshot_bytes_after": after.snapshot_bytes,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"pruned {removed} snapshot(s); {after.snapshots} left, "
        f"database {_bytes(before.bytes)} -> {_bytes(after.bytes)}"
    )


@chain_app.command("export-pgn")
def chain_export_pgn(
    ctx: typer.Context,
    out: Annotated[Path, typer.Option("--out", help="Directory for the PGN files.")],
    start_height: Annotated[int, typer.Option("--from", help="First block height to export.")] = 0,
    end_height: Annotated[
        int | None, typer.Option("--to", help="Last block height to export (default: tip).")
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Write every stored game's PGN to ``--out``, one file per proof.

    Files are named ``<height>-<proof_id>``, and existing files are not
    rewritten, so the command can run on a schedule next to a backup.
    """
    if start_height < 0:
        _fail("--from cannot be negative", code=2)
    if end_height is not None and end_height < start_height:
        _fail("--to cannot be before --from", code=2)
    params = _resolve_network(ctx, network)
    storage = Storage(_options(ctx).data_dir / "chain.sqlite")
    try:
        storage.bind_network(params)
        written = storage.export_pgn(out, start_height=start_height, end_height=end_height)
    finally:
        storage.close()
    payload = {
        "network": params.network_id,
        "out": str(out),
        "written": written,
        "from": start_height,
        "to": end_height,
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"wrote {written} PGN file(s) to {out}")


@chain_app.command("verify")
def chain_verify(
    ctx: typer.Context,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the database to belong to this network."),
    ] = None,
) -> None:
    """Replay every stored block through full validation and report the tip."""
    with _local_node(ctx, network) as service:
        payload = {
            "network": service.params.network_id,
            "ok": True,
            "blocks": len(service.chain.main_chain()),
            "height": service.height,
            "tip_hash": service.tip_hash,
            "genesis_hash": service.genesis_hash,
        }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"ok: {payload['blocks']} blocks replay to height {payload['height']} "
        f"({payload['tip_hash']})"
    )
