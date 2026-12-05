"""``sccp miner`` commands: run the miner and manage its on-chain keys."""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import typer

from sccp.chain.state import reveal_deadline_tip
from sccp.chain.tx import txid
from sccp.chess.engines import open_engine
from sccp.chess.variants import is_chess960
from sccp.config import (
    coins_to_units,
)
from sccp.crypto.wallet import (
    load_wallet,
)
from sccp.miner.engine_miner import EngineMiner, MinerConfig, MinerTick
from sccp.miner.heartbeat import Heartbeat
from sccp.wallet.service import WalletService

from ._apps import miner_app
from ._node_client import _local_node, _node_variants
from ._support import (
    DEFAULT_NODE_URL,
    _check_network,
    _coins,
    _echo_json,
    _fail,
    _nonce_secret,
    _options,
    _passphrase,
    _resolve_network,
    _run,
    _submit_transaction,
    _witness_keys,
)


@dataclass(slots=True)
class _MinerTally:
    """What the poll loop collected, kept in the order the relay reported it."""

    polls: int = 0
    joined: list[str] = field(default_factory=list)
    moves: list[str] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    proofs: list[str] = field(default_factory=list)
    claims: list[str] = field(default_factory=list)
    claim_transactions: dict[str, dict[str, object]] = field(default_factory=dict)
    resignations: list[str] = field(default_factory=list)
    refusals: list[str] = field(default_factory=list)

    def add(self, tick: MinerTick) -> None:
        """Fold one poll into the running totals."""
        self.joined.extend(tick.joined)
        self.moves.extend(tick.moves)
        self.results.extend(tick.results)
        self.proofs.extend(tick.proofs)
        self.claims.extend(tick.claims)
        for action in tick.claim_submissions:
            self.claim_transactions[action.txid] = action.as_dict()
        self.resignations.extend(tick.resignations)
        self.refusals.extend(tick.refusals)


def _poll_miner(
    miner: EngineMiner,
    heartbeat: Heartbeat | None,
    poll_seconds: float,
    iterations: int,
) -> tuple[_MinerTally, float]:
    """Poll the relay until ``iterations`` polls or Ctrl-C; always closes the miner."""
    tally = _MinerTally()
    started = time.monotonic()
    try:
        while True:
            tick = miner.run_once()
            if heartbeat is not None:
                # Beat after the poll: a heartbeat that only proves the process
                # started would hide exactly the wedged relay read it exists for.
                heartbeat.beat_or_warn()
            tally.add(tick)
            tally.polls += 1
            if iterations and tally.polls >= iterations:
                break
            time.sleep(poll_seconds)
    except KeyboardInterrupt:  # pragma: no cover - interactive only
        typer.echo("interrupted; shutting down", err=True)
    finally:
        miner.close()
    return tally, round(time.monotonic() - started, 3)


def _miner_payload(
    *,
    address: str,
    network: str,
    variant: str,
    relay: str,
    engine: str,
    tally: _MinerTally,
    seconds: float,
) -> dict[str, object]:
    """The document ``miner run --json`` prints."""
    return {
        "address": address,
        "network": network,
        "variant": variant,
        "relay": relay,
        "engine": engine,
        "polls": tally.polls,
        "seconds": seconds,
        "joined": tally.joined,
        "moves": tally.moves,
        "results": tally.results,
        "proofs": tally.proofs,
        "claims": tally.claims,
        "claim_transactions": list(tally.claim_transactions.values()),
        "resignations": tally.resignations,
        "refusals": tally.refusals,
    }


def _print_miner_summary(tally: _MinerTally, seconds: float) -> None:
    """The plain-text lines printed when the loop stops."""
    typer.echo(
        f"stopped after {tally.polls} polls ({seconds}s): "
        f"{len(tally.joined)} joins, {len(tally.moves)} moves, {len(tally.results)} results, "
        f"{len(tally.proofs)} proofs, {len(tally.claims)} timeout claims "
        f"({len(tally.claim_transactions)} submitted), "
        f"{len(tally.resignations)} resignations"
    )
    for claim in tally.claim_transactions.values():
        typer.echo(
            f"  timeout claim {claim['match_id']}: txid {claim['txid']}"
            + (" (in a block)" if claim["included"] else "")
        )
    for reason in dict.fromkeys(tally.refusals):
        typer.echo(f"  refused: {reason}")


@miner_app.command("run")
def miner_run(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile the miner signs with.")],
    relay: Annotated[str, typer.Option("--relay", help="Matchmaking relay base URL.")] = (
        "http://127.0.0.1:8646"
    ),
    relay_fallback: Annotated[
        list[str] | None,
        typer.Option(
            "--relay-fallback",
            help=(
                "Further relay base URL to try when --relay stops answering "
                "(repeatable, in preference order)."
            ),
        ),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives win proofs and timeout claims."),
    ] = None,
    submit_timeout_claims: Annotated[
        bool,
        typer.Option(
            "--submit-timeout-claims/--no-submit-timeout-claims",
            help=(
                "Sign and submit a bonded timeout_claim when this miner wins on "
                "time (default: on; needs --node and trusted witness keys)."
            ),
        ),
    ] = True,
    engine_path: Annotated[
        Path | None,
        typer.Option("--engine-path", help="UCI binary; overrides the profile's pinned build."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
    variant: Annotated[
        str,
        typer.Option(
            "--variant",
            help=(
                "Variant this miner plays: standard or a registered token's "
                "internal name (token-<ticket>)."
            ),
        ),
    ] = "standard",
    engine_profile: Annotated[
        str,
        typer.Option(
            "--engine-profile",
            help="Engine profile: stockfish-19, stockfish-18 or mock.",
        ),
    ] = "stockfish-19",
    require_pinned_engine: Annotated[
        bool,
        typer.Option(
            "--require-pinned-engine",
            help=(
                "Refuse to start unless the binary and every declared network match "
                "the pins in data/engines.json."
            ),
        ),
    ] = False,
    nodes_per_move: Annotated[
        int | None,
        typer.Option("--nodes-per-move", help="Search limit per move (default: network policy)."),
    ] = None,
    depth: Annotated[
        int | None,
        typer.Option("--depth", help="Fixed search depth instead of a node limit."),
    ] = None,
    max_games_per_epoch: Annotated[
        int | None,
        typer.Option(
            "--max-games-per-epoch",
            help="Availability quota (default: the round count).",
        ),
    ] = None,
    nonce_secret: Annotated[
        str | None,
        typer.Option(
            "--nonce-secret",
            help=(
                "32-byte hex availability secret; makes the miner submit its own "
                "availability and reveal transactions every epoch. Visible in `ps`: "
                "prefer --nonce-secret-file."
            ),
        ),
    ] = None,
    nonce_secret_file: Annotated[
        Path | None,
        typer.Option(
            "--nonce-secret-file",
            help=(
                "File holding the 32-byte hex availability secret (mode 0600). "
                "Preferred over --nonce-secret, which the process list exposes."
            ),
        ),
    ] = None,
    relay_witness_key: Annotated[
        list[str] | None,
        typer.Option(
            "--relay-witness-key",
            help="Public key (hex) of the relay's clock witness, to verify its receipts.",
        ),
    ] = None,
    relay_witness_key_file: Annotated[
        list[Path] | None,
        typer.Option(
            "--relay-witness-key-file",
            help="File holding a clock witness's hybrid public key (repeatable).",
        ),
    ] = None,
    witness_url: Annotated[
        list[str] | None,
        typer.Option(
            "--witness-url",
            help=(
                "Independent witness base URL to fall back on for a timeout claim's "
                "evidence (repeatable)."
            ),
        ),
    ] = None,
    move_delay_seconds: Annotated[
        float,
        typer.Option(
            "--move-delay-seconds",
            help=(
                "Wait this long before searching on our turn, so the seat can be "
                "flagged (default: 0, an honest pace)."
            ),
        ),
    ] = 0.0,
    resign_after_plies: Annotated[
        int | None,
        typer.Option(
            "--resign-after-plies",
            help=(
                "Resign on our turn once a game reaches this many plies, so games "
                "end decisively instead of drawing (default: never resign)."
            ),
        ),
    ] = None,
    poll_seconds: Annotated[
        float,
        typer.Option("--poll-seconds", help="Seconds to wait between relay polls."),
    ] = 1.0,
    heartbeat_file: Annotated[
        Path | None,
        typer.Option(
            "--heartbeat-file",
            help=(
                "Touch this file after every poll, so a healthcheck can tell a wedged "
                "miner from a quiet one. The deployment's miners all use it."
            ),
        ),
    ] = None,
    iterations: Annotated[
        int,
        typer.Option(
            "--iterations",
            help="Stop after N polls (0 keeps polling until interrupted).",
        ),
    ] = 0,
) -> None:
    """Play every match the relay assigns until interrupted."""
    if poll_seconds <= 0:
        _fail("--poll-seconds must be positive", code=2)
    if iterations < 0:
        _fail("--iterations cannot be negative", code=2)
    if resign_after_plies is not None and resign_after_plies < 1:
        _fail("--resign-after-plies must be at least 1 ply", code=2)
    if move_delay_seconds < 0:
        _fail("--move-delay-seconds cannot be negative", code=2)
    heartbeat = Heartbeat(heartbeat_file) if heartbeat_file is not None else None
    if heartbeat is not None:
        # Fail before the engine handshake and the relay poll, so a mistyped path
        # or an unwritable directory is one line at start-up instead of a
        # container that runs for hours and then gets restarted for a stale file.
        try:
            heartbeat.beat()
        except OSError as error:
            _fail(f"--heartbeat-file {heartbeat_file}: {error}", code=2)
    secret = _nonce_secret(nonce_secret, nonce_secret_file)
    params = _resolve_network(ctx, network)
    variants = _node_variants(node, params) if node is not None else None
    if variants is None or variant not in variants:
        _run(lambda: params.variant(variant))
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    selected = variants.get(variant) if variants is not None else None
    ruleset = selected.ruleset if selected is not None and selected.ruleset is not None else variant
    engine = _run(
        lambda: open_engine(
            engine_profile,
            binary=engine_path,
            chess960=is_chess960(ruleset),
            require_pinned=require_pinned_engine,
        )
    )
    witness_keys = _witness_keys(params, relay_witness_key or [], relay_witness_key_file or [])
    config = MinerConfig.for_network(
        params,
        wallet.signer,
        relay_url=relay,
        relay_fallbacks=tuple(relay_fallback or ()),
        node_url=node,
        nodes_per_move=nodes_per_move or params.nodes_per_move,
        depth=depth,
        max_games_per_epoch=max_games_per_epoch or params.rounds_per_epoch,
        nonce_secret=secret,
        witness_keys=witness_keys,
        witness_urls=tuple(witness_url or ()),
        resign_after_plies=resign_after_plies,
        variant=variant,
        variants=variants,
        move_delay_seconds=move_delay_seconds,
        submit_timeout_claims=submit_timeout_claims,
    )
    miner = EngineMiner(config, engine=engine)
    if not _options(ctx).json_output:
        typer.echo(
            f"miner {wallet.address} on {params.network_id} variant {variant} "
            f"polling {relay} with {engine.fingerprint}"
        )
        verification = getattr(engine, "verification", None)
        if verification is not None and not verification.ok:
            typer.echo(
                "warning: engine is not pinned: " + "; ".join(verification.problems),
                err=True,
            )
        if secret is not None and node is None:
            typer.echo("--nonce-secret needs --node; the availability pipeline is off", err=True)
        if submit_timeout_claims and node is None:
            typer.echo(
                "--submit-timeout-claims needs --node; timeout claims stay local",
                err=True,
            )
    tally, seconds = _poll_miner(miner, heartbeat, poll_seconds, iterations)
    payload = _miner_payload(
        address=wallet.address,
        network=params.network_id,
        variant=variant,
        relay=relay,
        engine=engine.fingerprint,
        tally=tally,
        seconds=seconds,
    )
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    _print_miner_summary(tally, seconds)


@miner_app.command("register")
def miner_register(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile to register.")],
    bond: Annotated[int, typer.Option("--bond", help="Bond to lock, in whole coins.")] = 10,
    engine: Annotated[
        str,
        typer.Option("--engine", help="Engine fingerprint recorded on chain."),
    ] = "stockfish-19",
    variant: Annotated[
        str,
        typer.Option(
            "--variant",
            help=(
                "Variant this registration plays: standard or a registered token's "
                "internal name (token-<ticket>)."
            ),
        ),
    ] = "standard",
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Sign a registration transaction against the local chain and submit it."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(params, service.chain.state, chain=service.chain).build_register(
                wallet.signer,
                engine=engine,
                bond=coins_to_units(bond),
                variant=variant,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "engine": engine,
        "variant": variant,
        "bond": coins_to_units(bond),
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(
        f"registered {wallet.address} for {variant} with a {_coins(coins_to_units(bond))} bond"
    )
    typer.echo(f"txid: {payload['txid']}")


@miner_app.command("renew")
def miner_renew(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile whose registration to extend.")],
    extend_epochs: Annotated[
        int,
        typer.Option(
            "--extend-epochs",
            help="Epochs to add to the registration lease.",
        ),
    ] = 0,
    bond: Annotated[
        int,
        typer.Option("--bond", help="Bond to add, in whole coins."),
    ] = 0,
    engine: Annotated[
        str | None,
        typer.Option("--engine", help="New engine fingerprint, when it changed."),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Extend a registration lease without locking a second bond.

    A registration covers ``registration_epochs`` epochs, and a fleet that lets
    it lapse falls off every roster at once: no proofs can be settled, no epoch
    is matchable, and finality stops. Re-registering renews the lease but locks
    the bond again, so this is the cheap renewal -- the lease moves, the stake
    does not.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(
                params, service.chain.state, chain=service.chain
            ).build_update_registration(
                wallet.signer,
                extend_epochs=extend_epochs or None,
                bond=coins_to_units(bond) if bond else None,
                engine=engine,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "extend_epochs": tx.payload.get("extend_epochs"),
        "bond": tx.payload.get("bond"),
        "engine": tx.payload.get("engine"),
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    changes: list[str] = []
    if extend_epochs:
        changes.append(f"{extend_epochs} more epoch(s)")
    if bond:
        changes.append(f"a {_coins(coins_to_units(bond))} top-up")
    if engine:
        changes.append(f"engine {engine}")
    typer.echo(f"renewed the registration of {wallet.address}: {', '.join(changes)}")
    typer.echo(f"txid: {payload['txid']}")


@miner_app.command("availability")
def miner_availability(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile committing availability.")],
    max_games: Annotated[
        int, typer.Option("--max-games", help="Games the miner offers in the target epoch.")
    ] = 1,
    nonce_secret: Annotated[
        str | None,
        typer.Option(
            "--nonce-secret",
            help="32-byte hex secret (default: freshly generated). Visible in `ps`.",
        ),
    ] = None,
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Commit availability for the epoch two ahead; print the secret and the reveal deadline."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    secret = nonce_secret or secrets.token_hex(32)
    with _local_node(ctx, params.network_id) as service:
        wallet_service = WalletService(params, service.chain.state, chain=service.chain)
        tx = _run(
            lambda: wallet_service.build_availability(
                wallet.signer,
                nonce_secret=secret,
                max_games=max_games,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    target = tx.payload.get("epoch")
    if not isinstance(target, int):
        _fail("the availability transaction carries no target epoch")
    deadline = reveal_deadline_tip(target, params)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "epoch": target,
        "max_games": max_games,
        "commitment": tx.payload.get("commitment"),
        "nonce_secret": secret,
        "reveal_by_tip": deadline,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"committed availability for epoch {target} ({max_games} games)")
    typer.echo(f"txid: {payload['txid']}")
    typer.echo(f"nonce secret (needed for the reveal): {secret}")
    typer.echo(
        f"reveal by tip {deadline} (block {deadline + 1} is the last of "
        f"epoch {target - 1}), or the commitment is void"
    )


@miner_app.command("reveal")
def miner_reveal(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile revealing availability.")],
    nonce_secret: Annotated[
        str,
        typer.Option(
            "--nonce-secret",
            help="The 32-byte hex secret used in the commitment. Visible in `ps`.",
        ),
    ],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Reveal the availability nonce so the epoch's beacon can be derived."""
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(params, service.chain.state, chain=service.chain).build_reveal(
                wallet.signer,
                nonce_secret,
            )
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "miner": wallet.address,
        "epoch": tx.payload.get("epoch"),
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"revealed for epoch {payload['epoch']}")
    typer.echo(f"txid: {payload['txid']}")
