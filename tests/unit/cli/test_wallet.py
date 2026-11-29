"""``sccp wallet``: keys, addresses, balances and pending submissions."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

from sccp.cli import PASSPHRASE_ENV, app
from sccp.config import DEVNET, TESTNET, UNITS_PER_COIN
from sccp.crypto.address import address_version, encode_address
from sccp.crypto.pq import hybrid_keypair_from_seed
from sccp.crypto.wallet import read_header
from sccp.wallet.pending import load_pending, pending_path, save_pending

from ._helpers import (
    FAST,
    MINER_ADDRESS,
    _new,
    _pending_entry,
    _write_secret,
    account_document,
    runner,
)


def test_help_lists_wallet_commands() -> None:
    result = runner.invoke(app, ["wallet", "--help"])
    assert result.exit_code == 0
    for command in ("new", "address", "export-mnemonic", "import-mnemonic", "import-seed"):
        assert command in result.stdout


def test_new_prints_address_and_writes_keyfile(
    tmp_path: Path, env: dict[str, str], vectors: dict[str, Any]
) -> None:
    result = _new(tmp_path, env)
    assert result.exit_code == 0, result.output
    address = result.stdout.strip()
    assert address.startswith("sccpt1")

    keyfile = tmp_path / "wallet.key"
    assert stat.S_IMODE(keyfile.stat().st_mode) == 0o600
    document = json.loads(keyfile.read_text(encoding="utf-8"))
    assert document["address"] == address
    assert document["network"] == "testnet"
    assert document["created_at"] == 1700000000

    again = runner.invoke(app, ["wallet", "address", "--key", str(keyfile)])
    assert again.exit_code == 0
    assert again.stdout.strip() == address


def test_the_env_passphrase_still_works_but_is_flagged(tmp_path: Path, env: dict[str, str]) -> None:
    """A variable is inherited by child processes; a 0600 file is not.

    The fallback keeps existing devnet scripts working, so it is used -- and
    every command that uses it says so, because silence would mean an operator
    never learns that the passphrase is readable from the environment of every
    process this one spawns.
    """
    result = _new(tmp_path, env)
    assert result.exit_code == 0, result.output
    assert f"warning: the passphrase came from {PASSPHRASE_ENV}" in result.stderr


def test_a_passphrase_file_is_the_quiet_form(
    tmp_path: Path, env: dict[str, str], passphrase: str
) -> None:
    secret = _write_secret(tmp_path / "passphrase", passphrase + "\n")
    result = runner.invoke(
        app,
        [
            "--passphrase-file",
            str(secret),
            "wallet",
            "new",
            "--out",
            str(tmp_path / "wallet.key"),
            *FAST,
        ],
        env={PASSPHRASE_ENV: ""},
    )
    assert result.exit_code == 0, result.output
    assert "warning" not in result.stderr


def test_new_json_output(tmp_path: Path, env: dict[str, str]) -> None:
    result = runner.invoke(
        app, ["--json", "wallet", "new", "--out", str(tmp_path / "w.key"), *FAST], env=env
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert set(payload) == {"address", "network", "public_key", "scheme", "keyfile"}
    assert payload["scheme"] == "ed25519-mldsa65"
    assert payload["network"] == "testnet"
    assert payload["address"].startswith("sccpt1")
    # 1-byte tag + 32-byte Ed25519 key + 1952-byte ML-DSA-65 key.
    assert len(bytes.fromhex(payload["public_key"])) == 1985
    assert address_version(payload["address"]) == 1

    header = read_header(tmp_path / "w.key")
    assert header.version == 2
    assert header.scheme == "ed25519-mldsa65"
    assert header.address == payload["address"]

    addressed = runner.invoke(
        app, ["--json", "wallet", "address", "--key", str(tmp_path / "w.key")]
    )
    assert addressed.exit_code == 0, addressed.output
    assert json.loads(addressed.stdout)["scheme"] == "ed25519-mldsa65"


def test_the_scheme_flag_is_gone(tmp_path: Path, env: dict[str, str]) -> None:
    """There is one scheme, so ``--scheme`` must not exist at all."""
    result = runner.invoke(
        app,
        ["wallet", "new", "--out", str(tmp_path / "w.key"), "--scheme", "ed25519", *FAST],
        env=env,
    )
    assert result.exit_code == 2
    assert "No such option" in result.stderr


def test_export_and_import_hybrid_mnemonic(tmp_path: Path, env: dict[str, str]) -> None:
    created = _new(tmp_path, env)
    assert created.exit_code == 0, created.output
    source = str(tmp_path / "wallet.key")

    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", source], env=env)
    assert exported.exit_code == 0, exported.output
    phrase = exported.stdout.strip()
    assert len(phrase.split()) == 24

    exported_json = runner.invoke(
        app, ["--json", "wallet", "export-mnemonic", "--key", source], env=env
    )
    assert exported_json.exit_code == 0, exported_json.output
    document = json.loads(exported_json.stdout)
    assert document["scheme"] == "ed25519-mldsa65"
    assert document["address"] == created.stdout.strip()
    assert document["mnemonic"] == phrase

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-mnemonic", "--out", str(restored), *FAST],
        input=phrase + "\n",
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip().splitlines()[-1] == created.stdout.strip()
    assert read_header(restored).scheme == "ed25519-mldsa65"


def test_import_mnemonic_reads_the_phrase_from_a_file(tmp_path: Path, env: dict[str, str]) -> None:
    created = _new(tmp_path, env)
    assert created.exit_code == 0, created.output
    exported = runner.invoke(
        app, ["wallet", "export-mnemonic", "--key", str(tmp_path / "wallet.key")], env=env
    )
    assert exported.exit_code == 0, exported.output

    backup = tmp_path / "wallet.mnemonic"
    backup.write_text(exported.stdout, encoding="utf-8")
    backup.chmod(0o600)
    restored = tmp_path / "restored.key"
    # No stdin at all: the file is the whole input, which is what makes this
    # usable from a script and from a shell without a terminal.
    imported = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(restored),
            "--mnemonic-file",
            str(backup),
            *FAST,
        ],
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip().splitlines()[-1] == created.stdout.strip()

    backup.chmod(0o644)
    exposed = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(tmp_path / "other.key"),
            "--mnemonic-file",
            str(backup),
            *FAST,
        ],
        env=env,
    )
    assert exposed.exit_code == 1
    assert "chmod 600" in exposed.output


def test_import_seed_hex_restores_the_same_address(tmp_path: Path, env: dict[str, str]) -> None:
    """The raw-seed path derives exactly the key the seed names."""
    seed_hex = bytes(range(32)).hex()
    expected = encode_address(
        hybrid_keypair_from_seed(bytes.fromhex(seed_hex)).public_key_bytes, TESTNET
    )
    seed_file = tmp_path / "wallet.seed"
    seed_file.write_text(seed_hex + "\n", encoding="utf-8")
    seed_file.chmod(0o600)

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-seed", "--out", str(restored), "--seed-file", str(seed_file), *FAST],
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    assert imported.stdout.strip() == expected
    assert read_header(restored).address == expected

    # The phrase is an encoding of the same seed, so both imports must agree.
    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", str(restored)], env=env)
    assert exported.exit_code == 0, exported.output
    from_phrase = tmp_path / "from-phrase.key"
    phrase_import = runner.invoke(
        app,
        [
            "wallet",
            "import-mnemonic",
            "--out",
            str(from_phrase),
            "--mnemonic-file",
            str(_write_secret(tmp_path / "wallet.mnemonic", exported.stdout)),
            *FAST,
        ],
        env=env,
    )
    assert phrase_import.exit_code == 0, phrase_import.output
    assert phrase_import.stdout.strip() == expected


def test_import_seed_rejects_a_malformed_or_exposed_seed(
    tmp_path: Path, env: dict[str, str]
) -> None:
    """A seed is 64 hex characters read from a file nobody else can read."""
    bad = tmp_path / "short.seed"
    bad.write_text("00ff\n", encoding="utf-8")
    bad.chmod(0o600)
    rejected = runner.invoke(
        app,
        ["wallet", "import-seed", "--out", str(tmp_path / "a.key"), "--seed-file", str(bad), *FAST],
        env=env,
    )
    assert rejected.exit_code == 1
    assert "64 characters" in rejected.output

    exposed = tmp_path / "exposed.seed"
    exposed.write_text("00" * 32 + "\n", encoding="utf-8")
    exposed.chmod(0o644)
    refused = runner.invoke(
        app,
        [
            "wallet",
            "import-seed",
            "--out",
            str(tmp_path / "b.key"),
            "--seed-file",
            str(exposed),
            *FAST,
        ],
        env=env,
    )
    assert refused.exit_code == 1
    assert "chmod 600" in refused.output


def test_network_override_and_mismatch(tmp_path: Path, env: dict[str, str]) -> None:
    mainnet = _new(tmp_path, env, "--network", "mainnet")
    assert mainnet.exit_code == 0, mainnet.output
    assert mainnet.stdout.strip().startswith("sccp1")
    keyfile = str(tmp_path / "wallet.key")

    ok = runner.invoke(app, ["wallet", "address", "--key", keyfile, "--network", "mainnet"])
    assert ok.exit_code == 0
    assert ok.stdout.strip() == mainnet.stdout.strip()

    clash = runner.invoke(app, ["--network", "testnet", "wallet", "address", "--key", keyfile])
    assert clash.exit_code == 1
    assert "belongs to network 'mainnet'" in clash.stderr


def test_existing_keyfile_requires_force(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env).exit_code == 0
    clash = _new(tmp_path, env)
    assert clash.exit_code == 1
    assert "already exists" in clash.stderr
    forced = _new(tmp_path, env, "--force")
    assert forced.exit_code == 0, forced.output


def test_unknown_network_exits_two(tmp_path: Path, env: dict[str, str]) -> None:
    result = runner.invoke(
        app,
        ["--network", "regtest", "wallet", "new", "--out", str(tmp_path / "w.key"), *FAST],
        env=env,
    )
    assert result.exit_code == 2
    assert "regtest" in result.stderr


def test_export_and_import_mnemonic(
    tmp_path: Path, env: dict[str, str], vectors: dict[str, Any]
) -> None:
    assert _new(tmp_path, env).exit_code == 0
    source = str(tmp_path / "wallet.key")

    exported = runner.invoke(app, ["wallet", "export-mnemonic", "--key", source], env=env)
    assert exported.exit_code == 0, exported.output
    phrase = exported.stdout.strip()
    assert len(phrase.split()) == 24

    restored = tmp_path / "restored.key"
    imported = runner.invoke(
        app,
        ["wallet", "import-mnemonic", "--out", str(restored), *FAST],
        input=phrase + "\n",
        env=env,
    )
    assert imported.exit_code == 0, imported.output
    original = runner.invoke(app, ["wallet", "address", "--key", source])
    assert imported.stdout.strip().splitlines()[-1] == original.stdout.strip()


def test_passphrase_file(tmp_path: Path, passphrase: str) -> None:
    secret = tmp_path / "pass.txt"
    secret.write_text(passphrase + "\n", encoding="utf-8")
    secret.chmod(0o600)
    keyfile = tmp_path / "wallet.key"
    global_args = ["--passphrase-file", str(secret)]

    created = runner.invoke(
        app,
        [*global_args, "wallet", "new", "--out", str(keyfile), *FAST],
        env={PASSPHRASE_ENV: ""},
    )
    assert created.exit_code == 0, created.output

    exported = runner.invoke(
        app,
        [*global_args, "wallet", "export-mnemonic", "--key", str(keyfile)],
        env={PASSPHRASE_ENV: ""},
    )
    assert exported.exit_code == 0, exported.output
    assert len(exported.stdout.split()) == 24


def test_wrong_passphrase_is_reported(tmp_path: Path, env: dict[str, str]) -> None:
    assert _new(tmp_path, env).exit_code == 0
    wrong = runner.invoke(
        app,
        ["wallet", "export-mnemonic", "--key", str(tmp_path / "wallet.key")],
        env={PASSPHRASE_ENV: "wrong"},
    )
    assert wrong.exit_code == 1
    assert "cannot decrypt" in wrong.stderr


def test_wallet_balance_and_empty_history(
    data_dir: Path, faucet_key: Path, env: dict[str, str]
) -> None:
    balance = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert balance.exit_code == 0, balance.output
    assert "1000000.00000000" in balance.stdout

    history = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "history",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert history.exit_code == 0, history.output
    assert "no transactions" in history.stdout


def test_wallet_send_submits_a_signed_transfer(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "sent 10.00000000" in result.stdout
    assert len(recorded_node) == 1
    tx = recorded_node[0]
    assert tx.type == "transfer"
    assert tx.payload["amount"] == 1_000_000_000


def test_wallet_send_works_with_only_a_node_and_no_chain_database(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A node that answers supplies the balance and nonce: no sync, no --data-dir."""
    data_dir = tmp_path / "no-chain"
    data_dir.mkdir()
    key = tmp_path / "alice.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=50 * UNITS_PER_COIN, nonce=7)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "sent 10.00000000" in result.stdout
    assert not (data_dir / "chain.sqlite").exists()
    assert len(recorded_node) == 1
    transfer = recorded_node[0]
    assert transfer.nonce == 7
    assert transfer.payload["amount"] == 10 * UNITS_PER_COIN


def test_wallet_send_takes_the_nonce_from_the_node_not_the_local_chain(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """The node checks the nonce, so its answer wins over a chain that lags it."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = account_document(address, spendable=5 * UNITS_PER_COIN, nonce=9)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "4",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert recorded_node[0].nonce == 9


def test_wallet_send_refusal_names_the_node_it_read_the_balance_from(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A refusal built on a node's numbers quotes the node, not --data-dir."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = account_document(address, spendable=5 * UNITS_PER_COIN, nonce=0)

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "12",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "has 5.00000000 spendable" in result.stderr
    assert "this balance came from the node at http://testnet.example:8645" in result.stderr
    assert recorded_node == []


def test_wallet_send_reports_a_node_it_cannot_read(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """An explicit --node that does not answer stops the command; it does not sign."""
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "10",
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 1
    assert "cannot read" in result.stderr
    assert "http://testnet.example:8645" in result.stderr
    assert recorded_node == []


def test_wallet_balance_reads_the_node_without_a_chain_database(
    tmp_path: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """`wallet balance --node` works off a node alone, and says where it read."""
    data_dir = tmp_path / "no-chain"
    data_dir.mkdir()
    key = tmp_path / "bob.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output
    address = created.stdout.strip()
    node_accounts[address] = account_document(address, spendable=50 * UNITS_PER_COIN, nonce=2)

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--node",
            "http://testnet.example:8645",
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["spendable"] == 50 * UNITS_PER_COIN
    assert payload["source"] == "http://testnet.example:8645"
    assert not (data_dir / "chain.sqlite").exists()
    assert recorded_node == []


def test_wallet_balance_falls_back_when_the_default_node_is_another_network(
    data_dir: Path,
    faucet_key: Path,
    env: dict[str, str],
    recorded_node: list[Any],
    node_accounts: dict[str, dict[str, object]],
) -> None:
    """A default node on another network must not hide the chain --data-dir holds."""
    from sccp.chain.genesis import faucet_keypair

    address = encode_address(faucet_keypair("devnet").public_key_bytes, DEVNET)
    node_accounts[address] = {
        **account_document(address, spendable=0, nonce=0),
        "network": "mainnet",
    }

    result = runner.invoke(
        app,
        [
            "--json",
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["spendable"] == 1_000_000 * UNITS_PER_COIN
    assert payload["source"] == str(data_dir / "chain.sqlite")

    # Named explicitly, the same node is a mistake worth stopping for.
    rejected = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
            "--node",
            "http://mainnet.example:8645",
        ],
        env=env,
    )
    assert rejected.exit_code == 1
    assert "serves mainnet, not devnet" in rejected.stderr
    assert recorded_node == []


def test_wallet_send_transfers_between_two_new_wallets(
    tmp_path: Path,
    data_dir: Path,
    env: dict[str, str],
    recorded_node: list[Any],
) -> None:
    """Create two wallets, fund one, and send coins to the other through the CLI."""
    from sccp.chain.genesis import faucet_keypair
    from sccp.chain.mempool import Mempool
    from sccp.chain.storage import Storage
    from sccp.config import coins_to_units
    from sccp.miner.block_builder import BlockBuilder
    from sccp.node.service import NodeService
    from sccp.wallet.service import WalletService

    alice_key = tmp_path / "alice.key"
    bob_key = tmp_path / "bob.key"
    wallets = (("alice", alice_key), ("bob", bob_key))
    addresses: dict[str, str] = {}
    for name, path in wallets:
        created = runner.invoke(
            app,
            ["wallet", "new", "--out", str(path), "--network", "devnet", *FAST],
            env=env,
        )
        assert created.exit_code == 0, created.output
        addresses[name] = created.stdout.strip()

    # New wallets start empty, so mine a faucet transfer that funds Alice.
    faucet = faucet_keypair("devnet")
    miner = hybrid_keypair_from_seed(bytes([9]) * 32)
    service = NodeService.open(DEVNET, storage=Storage(data_dir / "chain.sqlite"))
    try:
        pool = Mempool(params=DEVNET, tip_state=service.chain.state, book=service.chain.book)
        pool.add_transaction(
            WalletService(DEVNET, pool.projection).build_transfer(
                faucet, addresses["alice"], coins_to_units(100)
            )
        )
        funding = BlockBuilder(
            params=DEVNET, chain=service.chain, mempool=pool, keypair=miner
        ).build(timestamp=1_700_000_001)
        assert funding is not None
        assert service.ingest_block(funding).accepted
    finally:
        service.close()

    sent = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(alice_key),
            "--to",
            addresses["bob"],
            "--amount",
            "10",
        ],
        env=env,
    )
    assert sent.exit_code == 0, sent.output
    assert f"sent 10.00000000 to {addresses['bob']}" in sent.stdout
    assert len(recorded_node) == 1
    transfer = recorded_node[0]
    assert transfer.sender == addresses["alice"]
    assert transfer.payload["to"] == addresses["bob"]
    assert transfer.payload["amount"] == 10 * UNITS_PER_COIN

    # The recording node does not mine, so put the submitted transfer in a block
    # before reading the balances back through the CLI.
    service = NodeService.open(DEVNET, storage=Storage(data_dir / "chain.sqlite"))
    try:
        pool = Mempool(params=DEVNET, tip_state=service.chain.state, book=service.chain.book)
        pool.add_transaction(transfer)
        block = BlockBuilder(params=DEVNET, chain=service.chain, mempool=pool, keypair=miner).build(
            timestamp=1_700_000_002
        )
        assert block is not None
        assert service.ingest_block(block).accepted
    finally:
        service.close()

    balances: dict[str, Any] = {}
    for name, path in wallets:
        result = runner.invoke(
            app,
            [
                "--json",
                "--data-dir",
                str(data_dir),
                "wallet",
                "balance",
                "--network",
                "devnet",
                "--key",
                str(path),
            ],
            env=env,
        )
        assert result.exit_code == 0, result.output
        balances[name] = json.loads(result.stdout)

    assert balances["alice"]["spendable"] == (
        100 * UNITS_PER_COIN - 10 * UNITS_PER_COIN - DEVNET.min_fee
    )
    assert balances["bob"]["spendable"] == 10 * UNITS_PER_COIN


def test_wallet_send_refuses_an_empty_chain_in_coins(
    tmp_path: Path, data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """A genesis-only chain reports zero spendable; say why, in coins."""
    key = tmp_path / "empty.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "send",
            "--network",
            "devnet",
            "--key",
            str(key),
            "--to",
            MINER_ADDRESS,
            "--amount",
            "12",
        ],
        env=env,
    )
    assert result.exit_code == 1
    # 12 coins plus the minimum fee, printed as coins rather than base units.
    assert "has 0.00000000 spendable" in result.stderr
    assert "needs 12.00001000 (12.00000000 plus a 0.00001000 fee)" in result.stderr
    assert "holds only the genesis block" in result.stderr
    assert recorded_node == []


def test_wallet_balance_points_out_a_chain_with_no_blocks(
    tmp_path: Path, data_dir: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    key = tmp_path / "empty.key"
    created = runner.invoke(
        app, ["wallet", "new", "--out", str(key), "--network", "devnet", *FAST], env=env
    )
    assert created.exit_code == 0, created.output

    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "spendable 0.00000000" in result.stdout
    assert "holds only the genesis block" in result.stderr


def test_wallet_balance_is_quiet_on_a_funded_genesis_chain(
    data_dir: Path, faucet_key: Path, env: dict[str, str], recorded_node: list[Any]
) -> None:
    """The note explains an empty balance only; genesis funds are not a puzzle."""
    result = runner.invoke(
        app,
        [
            "--data-dir",
            str(data_dir),
            "wallet",
            "balance",
            "--network",
            "devnet",
            "--key",
            str(faucet_key),
        ],
        env=env,
    )
    assert result.exit_code == 0, result.output
    assert "spendable 1000000.00000000" in result.stdout
    assert result.stderr == ""


def test_sccp_network_env_selects_the_network_when_no_flag_is_given(
    tmp_path: Path, env: dict[str, str]
) -> None:
    created = _new(tmp_path, env, "--network", "devnet")
    assert created.exit_code == 0, created.output
    key = tmp_path / "wallet.key"

    ok = runner.invoke(
        app, ["wallet", "address", "--key", str(key)], env={**env, "SCCP_NETWORK": "devnet"}
    )
    assert ok.exit_code == 0, ok.output

    wrong = runner.invoke(
        app, ["wallet", "address", "--key", str(key)], env={**env, "SCCP_NETWORK": "testnet"}
    )
    assert wrong.exit_code == 1
    assert "belongs to network 'devnet'" in wrong.stderr


def test_pending_forget_requires_a_txid_or_all(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["--network", "devnet", "--data-dir", str(tmp_path), "wallet", "pending", "forget"],
    )
    assert result.exit_code == 2
    assert "give a txid or --all" in result.stderr
    assert not pending_path(tmp_path).exists()


def test_pending_forget_refuses_a_txid_and_all_together(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "aa" * 32,
            "--all",
        ],
    )
    assert result.exit_code == 2
    assert "not both" in result.stderr
    assert not pending_path(tmp_path).exists()


def test_pending_forget_drops_one_txid_on_one_network(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(
        path,
        [
            _pending_entry("aa" * 32, "devnet", nonce=0),
            _pending_entry("bb" * 32, "devnet", nonce=1),
            _pending_entry("cc" * 32, "testnet", nonce=0),
        ],
    )
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "aa" * 32,
        ],
    )
    assert result.exit_code == 0, result.output
    assert "forgot:       1 pending transaction(s) on devnet" in result.stdout
    assert [(entry.txid[:2], entry.network) for entry in load_pending(path)] == [
        ("bb", "devnet"),
        ("cc", "testnet"),
    ]


def test_pending_forget_all_is_scoped_to_the_selected_network(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(
        path,
        [
            _pending_entry("aa" * 32, "devnet", nonce=0),
            _pending_entry("bb" * 32, "devnet", nonce=1),
            _pending_entry("cc" * 32, "testnet", nonce=0),
        ],
    )
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "--all",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "forgot:       2 pending transaction(s) on devnet" in result.stdout
    remaining = load_pending(path)
    assert [(entry.txid[:2], entry.network) for entry in remaining] == [("cc", "testnet")]


def test_pending_forget_does_not_rewrite_when_nothing_matches(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(path, [_pending_entry("aa" * 32, "devnet")])
    stamp = 1_700_000_000_000_000_000
    os.utime(path, ns=(stamp, stamp))
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "dd" * 32,
        ],
    )
    assert result.exit_code == 1
    assert f"no pending entry for {'dd' * 32!r} on devnet" in result.stderr
    assert path.stat().st_mtime_ns == stamp
    assert [entry.txid for entry in load_pending(path)] == ["aa" * 32]


def test_pending_forget_all_names_the_network_when_it_is_empty(tmp_path: Path) -> None:
    path = pending_path(tmp_path)
    save_pending(path, [_pending_entry("cc" * 32, "testnet")])
    result = runner.invoke(
        app,
        [
            "--network",
            "devnet",
            "--data-dir",
            str(tmp_path),
            "wallet",
            "pending",
            "forget",
            "--all",
        ],
    )
    assert result.exit_code == 1
    assert "no pending entry for any pending transaction on devnet" in result.stderr
    assert [entry.txid for entry in load_pending(path)] == ["cc" * 32]
