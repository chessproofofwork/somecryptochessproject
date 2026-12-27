"""``sccp witness`` commands: run an independent clock witness."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from typing import Annotated

import typer

from sccp.chain.tx import txid
from sccp.crypto.wallet import (
    load_wallet,
)
from sccp.wallet.service import WalletService
from sccp.witness import WitnessService, create_witness_app

from ._apps import witness_app
from ._node_client import _local_node, _node_variants
from ._support import (
    DEFAULT_NODE_URL,
    _check_network,
    _echo_json,
    _fail,
    _options,
    _passphrase,
    _resolve_network,
    _run,
    _submit_transaction,
    _witness_keys,
)

POLL_LEARN_SECONDS = 30.0
"""How long a witness waits before re-reading the node's token registry.

The registry is what teaches a witness a custom token's time control. A node
that is replaying ``chain.sqlite`` answers nothing for minutes, and that used to
be the end of ``witness run``: the read ran before the API bound its port, so
the process exited and the container restarted in a loop whose only trace was a
healthcheck reporting `connection refused`.
"""


def _poll_forever(
    service: WitnessService,
    stop: Event,
    poll_seconds: float,
    learn: Callable[[], bool] | None = None,
    learn_seconds: float = POLL_LEARN_SECONDS,
) -> None:
    """Poll the relay until ``stop`` is set, retrying ``learn`` until it is done.

    ``learn`` is asked for a token registry and returns whether it has one;
    ``False`` is retried every ``learn_seconds`` rather than on every poll. The
    first round runs before the first wait, so the API is bound and answering
    ``/v1/status`` the moment the server starts: the poll used to run before
    uvicorn bound the port, where a slow or failing round kept the port unopened
    for as long as it lasted.
    """
    learn_at = 0.0
    while True:
        if learn is not None and time.monotonic() >= learn_at:
            if learn():
                learn = None
            else:
                learn_at = time.monotonic() + learn_seconds
        try:
            signed = service.poll()
        except Exception as exc:
            # ``poll`` swallows relay trouble itself, so anything reaching
            # here is a bug. Letting it end the thread would leave the API
            # up and answering /v1/status while nothing was ever signed
            # again -- a witness that looks healthy and attests to nothing.
            typer.echo(f"witness poll failed: {exc}", err=True)
        else:
            for match_id in signed:
                typer.echo(f"signed receipts for {match_id}", err=True)
        if stop.wait(poll_seconds):
            return


@witness_app.command("register")
def witness_register(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile registering as a clock witness.")],
    node: Annotated[
        str | None,
        typer.Option("--node", help="Node base URL that receives the transaction."),
    ] = None,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
) -> None:
    """Register a clock witness.

    A witness seat is standing and bond-free: it counts toward
    ``clock_witness_quorum`` for as long as the record exists, and running this
    again for the same key refreshes it for the fee (docs/design/NO_BOND.md §3).
    Clock duty is also folded into the miner set, so any registered miner can sign
    receipts; a dedicated witness key still works and costs only the fee.
    """
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    params = wallet.network_params
    with _local_node(ctx, params.network_id) as service:
        tx = _run(
            lambda: WalletService(
                params, service.chain.state, chain=service.chain
            ).build_register_witness(wallet.signer)
        )
    receipt = _submit_transaction(ctx, node or DEFAULT_NODE_URL, tx)
    payload = {
        "txid": txid(tx),
        "network": params.network_id,
        "witness": wallet.address,
        "accepted": receipt.get("accepted"),
    }
    if _options(ctx).json_output:
        _echo_json(payload)
        return
    typer.echo(f"registered {wallet.address} as a standing clock witness")
    typer.echo(f"txid: {payload['txid']}")


@witness_app.command("run")
def witness_run(
    ctx: typer.Context,
    key: Annotated[Path, typer.Option("--key", help="Keyfile the witness signs with.")],
    relay: Annotated[
        str,
        typer.Option("--relay", help="Matchmaking relay to observe."),
    ] = "http://127.0.0.1:8646",
    node: Annotated[
        str | None,
        typer.Option(
            "--node",
            help="Node base URL; its /v1/tokens registry teaches the witness custom tokens.",
        ),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Interface to bind.")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="Port to bind.")] = 8647,
    network: Annotated[
        str | None,
        typer.Option("--network", help="Require the keyfile to belong to this network."),
    ] = None,
    relay_witness_key: Annotated[
        list[str] | None,
        typer.Option(
            "--relay-witness-key",
            help="Public key (hex) of a witness whose receipts to verify (repeatable).",
        ),
    ] = None,
    relay_witness_key_file: Annotated[
        list[Path] | None,
        typer.Option(
            "--relay-witness-key-file",
            help="File holding a witness's hybrid public key (repeatable).",
        ),
    ] = None,
    poll_seconds: Annotated[
        float,
        typer.Option("--poll-seconds", help="Seconds between relay polls."),
    ] = 2.0,
) -> None:
    """Observe a relay and publish evidence signed with this key.

    The witness is read-only towards the relay: it fetches every open match's
    receipts, checks the clock arithmetic with the protocol's own verifier, and
    co-signs what it observed. Its bundle is served on
    ``GET /v1/matches/{id}/receipts``, so ``sccp miner run --witness-url`` can
    settle a timeout even when the relay cannot produce the evidence itself.

    ``--relay-witness-key``/``--relay-witness-key-file`` name the keys whose
    signatures the witness checks before adding its own. A receipt carrying no
    signature at all is signed anyway and reported: that is a relay running
    without ``--witness-key``, which attests to nothing on its own.

    ``--node`` names the node whose ``/v1/tokens`` registry teaches this witness
    the chain's custom tokens. A node that cannot answer does not end the
    command: the API binds first and the registry is asked for again every 30 s,
    which is what a node replaying ``chain.sqlite`` needs.
    """
    if poll_seconds <= 0:
        _fail("--poll-seconds must be positive", code=2)
    params = _resolve_network(ctx, network)
    passphrase = _passphrase(ctx, confirm=False)
    wallet = _run(lambda: load_wallet(key, passphrase))
    _check_network(ctx, network, wallet.network)
    trusted = dict(_witness_keys(params, relay_witness_key or [], relay_witness_key_file or []))
    service = WitnessService(
        params,
        wallet.signer,
        relay_url=relay,
        relay_keys=trusted,
    )
    state = service.status()
    typer.echo(
        f"witness {state['address']} on {params.network_id} watching {relay} "
        f"({len(trusted)} trusted key(s), quorum {params.clock_witness_quorum})"
    )
    stop = Event()

    def learn_tokens() -> bool:
        """Read the node's token registry; a node that cannot answer is retried."""
        if node is None:
            return True
        try:
            service.variants = _node_variants(node, params)
        except typer.Exit:
            # ``_node_variants`` has already said why on stderr. The witness is
            # still a witness without custom tokens -- it audits standard chess
            # -- so it serves, and asks again.
            typer.echo(f"witness has no token registry yet; retrying {node}/v1/tokens", err=True)
            return False
        return True

    thread = Thread(
        target=_poll_forever,
        args=(service, stop, poll_seconds),
        kwargs={"learn": learn_tokens},
        name="witness-poll",
        daemon=True,
    )
    thread.start()
    import uvicorn

    try:
        uvicorn.run(create_witness_app(service), host=host, port=port)
    finally:
        stop.set()
        thread.join(timeout=5)
        service.close()
