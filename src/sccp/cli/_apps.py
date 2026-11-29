"""The Typer app objects and the sub-app tree.

Split out so command modules can attach to an app without importing the package
``__init__`` (which would be a cycle).
"""

from __future__ import annotations

import typer

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="A cryptocurrency whose proof of work is winning chess games.",
)
wallet_app = typer.Typer(no_args_is_help=True, help="Create, inspect and back up wallets.")
wallet_pending_app = typer.Typer(
    no_args_is_help=True, help="Inspect and forget this machine's pending transactions."
)
wallet_app.add_typer(wallet_pending_app, name="pending")
app.add_typer(wallet_app, name="wallet")
verify_app = typer.Typer(no_args_is_help=True, help="Verify games and proofs offline.")
app.add_typer(verify_app, name="verify")
matchmaker_app = typer.Typer(no_args_is_help=True, help="Run and inspect the matchmaking relay.")
app.add_typer(matchmaker_app, name="matchmaker")
node_app = typer.Typer(no_args_is_help=True, help="Run and query a full node.")
app.add_typer(node_app, name="node")
token_app = typer.Typer(no_args_is_help=True, help="Read one token and its local notes.")
token_note_app = typer.Typer(
    no_args_is_help=True, help="Inspect and edit this machine's token notes."
)
token_app.add_typer(token_note_app, name="note")
node_app.add_typer(token_app, name="token")
miner_app = typer.Typer(no_args_is_help=True, help="Run a miner and manage its on-chain keys.")
app.add_typer(miner_app, name="miner")
witness_app = typer.Typer(no_args_is_help=True, help="Run an independent clock witness.")
app.add_typer(witness_app, name="witness")
chain_app = typer.Typer(no_args_is_help=True, help="Read the chain stored in --data-dir.")
app.add_typer(chain_app, name="chain")
devnet_app = typer.Typer(no_args_is_help=True, help="Run a whole network in one process.")
app.add_typer(devnet_app, name="devnet")
faucet_app = typer.Typer(no_args_is_help=True, help="Send testnet coins from the public faucet.")
app.add_typer(faucet_app, name="faucet")

dex_app = typer.Typer(
    no_args_is_help=True,
    help="Create pools, provide liquidity and swap on the on-chain DEX.",
)
app.add_typer(dex_app, name="dex")

bridge_app = typer.Typer(
    no_args_is_help=True,
    help="Publish ETH/ZQWX orders and lock, claim or refund bridge HTLCs.",
)
app.add_typer(bridge_app, name="bridge")
