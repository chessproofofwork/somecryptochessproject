"""Follow the chain's epoch so the relay matches the roster the chain chose.

A relay config pins one epoch: its beacon, its roster and the per-miner game
quotas. That is enough to start, but the chain moves on. Availability is
committed ``availability_lead`` epochs ahead and revealed one epoch ahead, so
the roster for epoch ``E`` is fixed by ``E``'s first block; a relay that keeps
playing the epoch it was configured with therefore plays matches whose proofs
the chain no longer accepts.

This module closes that gap: it polls the node, and as soon as the chain has
opened a later, matchable epoch it hands the relay that epoch's beacon and
roster (:meth:`~sccp.miner.matchmaker.Matchmaker.advance_epoch`). Everything the
relay decides -- pairings, quotas, round numbers -- then follows from chain
state rather than from the config file.

:func:`relay_config_from_chain` also lets a relay *start* from chain state, with
no ``relay.json`` roster at all: it reads ``/v1/status`` for the tip height and
``/v1/epochs/{e}`` for that epoch's beacon and roster. A miner that registers,
bonds and covers an epoch with availability is therefore admitted in the epoch
its availability covers, without an operator editing a file.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from sccp.chain.state import epoch_of
from sccp.config import NetworkParams, VariantParams, get_network
from sccp.errors import RelayError
from sccp.miner.matchmaker import Matchmaker
from sccp.protocol.models import Beacon, RosterMember
from sccp.protocol.pairing import RosterEntry

MINIMUM_MINERS = 2
"""A round needs two seats, so an epoch with fewer matchable miners is skipped."""


def relay_config_from_chain(
    node: EpochNode,
    params: NetworkParams,
    *,
    policy: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Build a relay config from the chain's current epoch.

    This is the bootstrap half of ``roster_source = "chain"``: a relay with no
    ``relay.json`` roster asks the node for its tip height, derives the epoch
    that height belongs to, and reads that epoch's ``/v1/epochs/{e}`` document.
    ``policy`` may carry relay-only settings such as ``round_seconds``,
    ``timeout_seconds``, ``open_round`` or ``require_witnesses``; its ``beacon``
    and ``roster`` are ignored, because those must come from the chain.

    Raises :class:`~sccp.errors.RelayError` when the node is unreachable, the
    current epoch has not opened, or it is not matchable yet. The caller starts
    the relay after the chain has registrations, bonds and availability for this
    epoch; once started, :class:`EpochFollower` advances it on later epochs.

    The document also carries the node's reported clock-witness count, because the
    relay's pairing gate is closed until it knows one (audit S-02) and this is the
    last moment a count can be read before the relay starts.
    """
    params = get_network(params)
    status = node.status()
    height = _int_field(status, "height", where="/v1/status")
    epoch = epoch_of(height, params)
    try:
        view = node.epoch(epoch)
    except RelayError as exc:
        raise RelayError(
            f"epoch {epoch} at height {height} has not opened; retry after the next block ({exc})"
        ) from None
    document = relay_config_from_epoch(epoch, view, params=params, policy=policy)
    # The relay's pairing gate is closed until it knows the epoch's clock-witness
    # count (audit S-02), and this is the one place that holds the node before the
    # relay starts: the count the follow loop would poll on its first tick goes into
    # the document, so a chain-mode relay pairs immediately instead of waiting.
    coverage = status.get("witnesses")
    if isinstance(coverage, int) and not isinstance(coverage, bool) and coverage >= 0:
        document["witness_coverage"] = coverage
    return document


def relay_config_from_epoch(
    epoch: int,
    view: Mapping[str, object],
    *,
    params: NetworkParams,
    policy: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Turn one ``/v1/epochs/{epoch}`` document into a relay config.

    The returned document is the same shape ``Matchmaker.from_document`` accepts:
    ``network``, ``beacon`` and a ``roster`` whose entries carry public keys,
    engine fingerprints, quotas and pairing metadata. Only chain-visible members
    are admitted: a miner with no engine fingerprint or a zero quota is skipped,
    exactly as the follower skips it on a later epoch.
    """
    params = get_network(params)
    reported = view.get("epoch")
    if reported != epoch:
        raise RelayError(f"node returned epoch {reported!r} for epoch {epoch}")
    network = view.get("network")
    if network is not None and network != params.network_id:
        raise RelayError(f"epoch {epoch} is for {network!r}, relay is on {params.network_id!r}")
    if view.get("matchable") is not True:
        raise RelayError(
            f"epoch {epoch} is not matchable yet; wait until its registrations, bonds "
            "and availability have settled"
        )
    beacon_document = view.get("beacon")
    if not isinstance(beacon_document, Mapping):
        raise RelayError(f"epoch {epoch} has no beacon object")
    try:
        beacon = Beacon.model_validate(beacon_document)
    except ValueError as exc:
        raise RelayError(f"epoch {epoch} beacon is invalid: {exc}") from None
    if beacon.epoch != epoch:
        raise RelayError(f"epoch {epoch} carries a beacon for epoch {beacon.epoch}")

    entries, public_keys, engines = _roster_entries(epoch, view)
    if len(entries) < MINIMUM_MINERS:
        raise RelayError(
            f"epoch {epoch} has {len(entries)} matchable miner(s); "
            f"a round needs at least {MINIMUM_MINERS}"
        )
    roster: dict[str, object] = {}
    for address, entry in entries.items():
        member: dict[str, object] = {
            "public_key": public_keys[address],
            "engine": engines[address],
            "max_games": entry.max_games,
            "variant": entry.variant,
        }
        roster[address] = member

    document: dict[str, object] = {}
    if policy is not None:
        policy_network = policy.get("network")
        if policy_network is not None and policy_network != params.network_id:
            raise RelayError(
                f"config is for {policy_network!r}, but the relay is on {params.network_id!r}"
            )
        document.update(
            {key: value for key, value in policy.items() if key not in ("beacon", "roster")}
        )
    document.update(
        {
            "network": params.network_id,
            "beacon": beacon.model_dump(mode="json"),
            "roster": roster,
            "roster_source": "chain",
        }
    )
    return document


class EpochNode(Protocol):
    """The node calls the follower needs: tip height and one epoch's roster."""

    def status(self) -> Mapping[str, object]:
        """The node's ``/v1/status`` document."""

    def epoch(self, epoch: int) -> Mapping[str, object]:
        """The node's ``/v1/epochs/{epoch}`` document."""

    def tokens(self) -> Mapping[str, object]:
        """The node's ``/v1/tokens`` document."""


@dataclass(frozen=True, slots=True)
class EpochAdvance:
    """One successful move onto a later epoch."""

    epoch: int
    miners: int

    def describe(self) -> str:
        """A one-line summary for the relay's log."""
        return f"epoch {self.epoch} with {self.miners} matchable miner(s)"


@dataclass(slots=True)
class EpochFollower:
    """Keep a relay's beacon and roster in step with the chain."""

    params: NetworkParams
    matchmaker: Matchmaker
    node: EpochNode

    def __post_init__(self) -> None:
        self.params = get_network(self.params)

    @property
    def epoch(self) -> int:
        """The epoch the relay is currently matching for."""
        return self.matchmaker.beacon.epoch

    def step(self) -> EpochAdvance | None:
        """Advance the relay to the chain's epoch, when it is matchable.

        Returns ``None`` while the chain is on the relay's own epoch, has not
        opened the next one yet, or has too few matchable miners to pair. The
        node's clock-witness count is refreshed on every poll, whatever the
        epoch does. A node that cannot be reached raises
        :class:`~sccp.errors.RelayError`, which the caller turns into a log line
        and retries on the next poll.
        """
        status = self.node.status()
        height = _int_field(status, "height", where="/v1/status")
        # Coverage changes within an epoch too (a witness can be slashed, or a
        # registration can expire), so it is refreshed on every poll rather than
        # only when the relay moves.
        coverage = status.get("witnesses")
        if coverage is not None:
            if not isinstance(coverage, int) or isinstance(coverage, bool) or coverage < 0:
                raise RelayError(f"/v1/status did not return a usable 'witnesses': {coverage!r}")
            self.matchmaker.set_witness_coverage(coverage)
        # Tokens are immutable once registered, so a poll that returns the same
        # list only reasserts what the relay already knows. Fetching them before
        # the epoch check lets a registration become matchable in the epoch the
        # chain opens it in, without restarting the relay.
        tokens = getattr(self.node, "tokens", None)
        if callable(tokens):
            self.matchmaker.set_variants(_token_variants(tokens()))
        target = epoch_of(height, self.params)
        if target <= self.epoch:
            return None
        try:
            view = self.node.epoch(target)
        except RelayError:
            # The chain has not opened the epoch yet: the next block will.
            return None
        return self.apply(target, view)

    def apply(self, epoch: int, view: Mapping[str, object]) -> EpochAdvance | None:
        """Advance the relay using one ``/v1/epochs/{epoch}`` document."""
        reported = view.get("epoch")
        if reported != epoch:
            raise RelayError(f"node returned epoch {reported!r} for epoch {epoch}")
        if view.get("matchable") is not True:
            return None
        beacon_document = view.get("beacon")
        if not isinstance(beacon_document, Mapping):
            return None
        try:
            beacon = Beacon.model_validate(beacon_document)
        except ValueError as exc:
            raise RelayError(f"epoch {epoch} beacon is invalid: {exc}") from None
        if beacon.epoch != epoch:
            raise RelayError(f"epoch {epoch} carries a beacon for epoch {beacon.epoch}")

        entries, public_keys, engines = _roster_entries(epoch, view)
        if len(entries) < MINIMUM_MINERS:
            return None
        advanced = self.matchmaker.advance_epoch(
            beacon,
            roster=entries,
            public_keys=public_keys,
            engines=engines,
        )
        return EpochAdvance(epoch=epoch, miners=len(entries)) if advanced else None


def _token_variants(document: Mapping[str, object]) -> dict[str, VariantParams]:
    """Turn ``/v1/tokens`` into the relay's variant registry."""
    raw = document.get("tokens")
    if not isinstance(raw, list):
        raise RelayError("/v1/tokens did not return a 'tokens' list")
    variants: dict[str, VariantParams] = {}
    fields = set(VariantParams.model_fields)
    for item in raw:
        if not isinstance(item, Mapping):
            raise RelayError("/v1/tokens entries must be objects")
        name = item.get("name")
        if not isinstance(name, str) or not name:
            raise RelayError("/v1/tokens entry has no name")
        try:
            variants[name] = VariantParams.model_validate(
                {key: value for key, value in item.items() if key in fields}
            )
        except ValueError as exc:
            raise RelayError(f"/v1/tokens entry {name} is invalid: {exc}") from None
    return variants


def _roster_entries(
    epoch: int, view: Mapping[str, object]
) -> tuple[dict[str, RosterEntry], dict[str, str], dict[str, str]]:
    """Split an epoch view into the roster, its keys and its engine fingerprints."""
    document = view.get("roster")
    if not isinstance(document, Mapping):
        raise RelayError(f"epoch {epoch} has no roster object")
    quotas = view.get("quotas")
    quota_by_miner = quotas if isinstance(quotas, Mapping) else {}
    entries: dict[str, RosterEntry] = {}
    public_keys: dict[str, str] = {}
    engines: dict[str, str] = {}
    for address, raw in document.items():
        if not isinstance(address, str) or not isinstance(raw, Mapping):
            raise RelayError(f"epoch {epoch} roster entries must map an address to an object")
        try:
            member = RosterMember.model_validate(raw)
        except ValueError as exc:
            raise RelayError(f"epoch {epoch} roster entry {address} is invalid: {exc}") from None
        if member.engine is None:
            continue
        quota = quota_by_miner.get(address, member.max_games)
        if not isinstance(quota, int) or isinstance(quota, bool) or quota < 1:
            continue
        entries[address] = RosterEntry(
            address=address,
            max_games=quota,
            variant=member.variant,
        )
        public_keys[address] = member.public_key
        engines[address] = member.engine
    return entries, public_keys, engines


def _int_field(document: Mapping[str, object], key: str, *, where: str) -> int:
    """Read a non-negative integer field, or raise."""
    value = document.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise RelayError(f"{where} did not return a usable {key!r}: {value!r}")
    return value


__all__ = [
    "MINIMUM_MINERS",
    "EpochAdvance",
    "EpochFollower",
    "EpochNode",
    "relay_config_from_chain",
    "relay_config_from_epoch",
]
