"""Off-chain token descriptions and approvals, stored beside the wallet.

The chain commits to a token's identity, rules, issuance and clock. It does not
carry prose, and it must not: a description is reviewable text that can change
without changing consensus. The web explorer keeps an editorial registry in
``src/web/src/lib/tokenDescriptions.ts`` and reads the node's ``approved`` flag;
a CLI user has neither, so this module gives the command line a small local
registry.

A note is keyed by the immutable token id and keeps the ticket and internal name
as aliases, so a user can approve a token once and still find it by whichever
identifier the node's routes accept. Notes live in ``token-notes.json`` under
``--data-dir`` with owner-only permissions, next to the pending-transaction
journal. Nothing here is consensus data; deleting the file only loses the prose
and local approval marks.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sccp.config import C960_ASSET_ID, C960_TICKET, C960_VARIANT

TOKEN_NOTES_FILENAME = "token-notes.json"
"""Name of the local token registry inside the data directory."""

TOKEN_NOTES_FORMAT_VERSION = 1
"""Schema version of the registry document."""

C960_DESCRIPTION = (
    "Chess960 is chess with the back-rank pieces shuffled into one of 960 legal "
    "starting positions. ZQWX settles it as an ordinary chain-registered token: "
    "each match starts from a beacon-selected Chess960 position, and a win pays "
    "C960 out of that block's C960 mint -- most of it to the winner, a share to "
    "the miner that sealed the block for carrying the proof. A C960 win is not "
    "weighed: it fills no proof quota and earns no chain work or finality "
    "weight, so a block needs ZQWX wins to be mined at all, and every fee is "
    "still paid in native ZQWX. The shipped token was registered at genesis "
    "with ticket 0960 and no premine, so every C960 in existence has been mined."
)
"""The editorial description of the shipped C960 token."""

C960_SOURCE = "ZQWX project documentation"

UNAPPROVED_DESCRIPTION = (
    "This is not a preapproved token. Its existence, rules, issuance and activity "
    "above are recorded on chain, but the display name and ticker are supplied by "
    "the token's creator and have not been reviewed by this explorer. Verify the "
    "token id before trading or relying on it."
)
"""The generic warning shown for a token the node has not approved."""

_BUILTIN_REFERENCES: frozenset[str] = frozenset({C960_TICKET, C960_VARIANT, C960_ASSET_ID})


class TokenNoteError(ValueError):
    """The local token registry cannot be read or written."""


@dataclass(frozen=True, slots=True)
class TokenNote:
    """One off-chain description a user approved for a chain token."""

    network: str
    token_id: str
    ticket: str | None
    name: str
    description: str
    source: str | None = None
    approved: bool = True
    pinned_at: float = 0.0

    @property
    def references(self) -> tuple[str, ...]:
        """Every identifier that resolves to this note."""
        return tuple(
            value
            for value in (self.token_id, self.ticket, self.name)
            if isinstance(value, str) and value
        )

    def matches(self, reference: str) -> bool:
        """Whether ``reference`` names this token."""
        return reference in self.references

    def as_document(self) -> dict[str, object]:
        """The JSON object stored in the registry."""
        return {
            "network": self.network,
            "token_id": self.token_id,
            "ticket": self.ticket,
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "approved": self.approved,
            "pinned_at": self.pinned_at,
        }

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> TokenNote:
        """Parse one stored note, refusing a malformed registry entry."""
        try:
            network = document["network"]
            token_id = document["token_id"]
            name = document["name"]
            description = document["description"]
            approved = document["approved"]
            pinned_at = document["pinned_at"]
        except KeyError as exc:
            raise TokenNoteError(f"token note is missing {exc.args[0]!r}") from exc
        if not all(
            isinstance(value, str) and value for value in (network, token_id, name, description)
        ):
            raise TokenNoteError(
                "token note has a malformed network, token_id, name or description"
            )
        ticket = document.get("ticket")
        if ticket is not None and not isinstance(ticket, str):
            raise TokenNoteError("token note has a malformed ticket")
        source = document.get("source")
        if source is not None and not isinstance(source, str):
            raise TokenNoteError("token note has a malformed source")
        if not isinstance(approved, bool):
            raise TokenNoteError("token note has a malformed approved flag")
        if not isinstance(pinned_at, (int, float)) or isinstance(pinned_at, bool):
            raise TokenNoteError("token note has a malformed pinned_at")
        return cls(
            network=network,
            token_id=token_id,
            ticket=ticket,
            name=name,
            description=description,
            source=source,
            approved=approved,
            pinned_at=float(pinned_at),
        )


@dataclass(frozen=True, slots=True)
class TokenProse:
    """The description and review status to show for one token."""

    body: str
    source: str | None
    reviewed: bool
    local: bool
    builtin: bool


def token_notes_path(data_dir: Path) -> Path:
    """The registry path for ``--data-dir``."""
    return data_dir / TOKEN_NOTES_FILENAME


def load_token_notes(path: Path) -> list[TokenNote]:
    """Read the registry, treating a missing file as an empty one."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise TokenNoteError(f"cannot read {path}: {exc}") from exc
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise TokenNoteError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(document, Mapping):
        raise TokenNoteError(f"{path} does not hold a token-note document")
    version = document.get("version")
    if version != TOKEN_NOTES_FORMAT_VERSION:
        raise TokenNoteError(
            f"{path} uses token-note version {version!r}, not {TOKEN_NOTES_FORMAT_VERSION}"
        )
    raw_notes = document.get("notes", [])
    if not isinstance(raw_notes, list):
        raise TokenNoteError(f"{path} has a non-list 'notes' field")
    notes: list[TokenNote] = []
    for raw in raw_notes:
        if not isinstance(raw, Mapping):
            raise TokenNoteError(f"{path} contains a non-object note")
        notes.append(TokenNote.from_document(raw))
    return notes


def save_token_notes(path: Path, notes: Iterable[TokenNote]) -> None:
    """Write the registry atomically with owner-only permissions."""
    document = {
        "version": TOKEN_NOTES_FORMAT_VERSION,
        "notes": [note.as_document() for note in notes],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    temporary: str | None = None
    try:
        descriptor, temporary = tempfile.mkstemp(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise TokenNoteError(f"cannot write {path}: {exc}") from exc
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                os.unlink(temporary)


def note_for(
    notes: Iterable[TokenNote], *, network: str, references: Sequence[str]
) -> TokenNote | None:
    """The local note whose token id, ticket or name is in ``references``."""
    wanted = {reference for reference in references if reference}
    for note in notes:
        if note.network != network:
            continue
        if any(reference in wanted for reference in note.references):
            return note
    return None


def remember_token_note(
    path: Path,
    *,
    network: str,
    token: Mapping[str, object],
    description: str,
    source: str | None = None,
) -> TokenNote:
    """Approve one node token for local display, replacing any older note."""
    token_id = _required_text(token, "token_id")
    name = _required_text(token, "name")
    ticket_value = token.get("ticket")
    ticket = ticket_value if isinstance(ticket_value, str) else None
    note = TokenNote(
        network=network,
        token_id=token_id,
        ticket=ticket,
        name=name,
        description=description,
        source=source,
        approved=True,
        pinned_at=time.time(),
    )
    kept = [
        existing
        for existing in load_token_notes(path)
        if not (existing.network == network and existing.token_id == token_id)
    ]
    kept.append(note)
    save_token_notes(path, kept)
    return note


def forget_token_note(path: Path, *, network: str, reference: str) -> bool:
    """Drop the note that ``reference`` names; report whether one was removed."""
    notes = load_token_notes(path)
    kept = [note for note in notes if not (note.network == network and note.matches(reference))]
    if len(kept) == len(notes):
        return False
    save_token_notes(path, kept)
    return True


def token_prose(token: Mapping[str, object], notes: Iterable[TokenNote]) -> TokenProse | None:
    """The description to show for one ``TokenView`` document.

    Approval is checked first: a token the node has not approved always gets
    the generic warning, even if a local note or an editorial entry matches it.
    """
    network = _required_text(token, "network")
    references = _token_references(token)
    if token.get("approved") is False:
        return TokenProse(
            body=UNAPPROVED_DESCRIPTION,
            source=None,
            reviewed=False,
            local=False,
            builtin=False,
        )
    note = note_for(notes, network=network, references=references)
    if note is not None:
        return TokenProse(
            body=note.description,
            source=note.source,
            reviewed=True,
            local=True,
            builtin=False,
        )
    if any(reference in _BUILTIN_REFERENCES for reference in references):
        return TokenProse(
            body=C960_DESCRIPTION,
            source=C960_SOURCE,
            reviewed=True,
            local=False,
            builtin=True,
        )
    return None


def token_is_locally_approved(token: Mapping[str, object], notes: Iterable[TokenNote]) -> bool:
    """Whether a user note approves this token on its network."""
    network = _required_text(token, "network")
    return note_for(notes, network=network, references=_token_references(token)) is not None


def _token_references(token: Mapping[str, object]) -> tuple[str, ...]:
    values = [
        _required_text(token, "token_id"),
        _required_text(token, "name"),
    ]
    ticket = token.get("ticket")
    if isinstance(ticket, str) and ticket:
        values.append(ticket)
    return tuple(values)


def _required_text(document: Mapping[str, object], key: str) -> str:
    value = document.get(key)
    if not isinstance(value, str) or not value:
        raise TokenNoteError(f"token document has no {key!r} string")
    return value
