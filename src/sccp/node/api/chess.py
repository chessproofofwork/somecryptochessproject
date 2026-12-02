"""``/v1`` routes derived from games: ratings, transcripts and matches."""

from __future__ import annotations

from fastapi import FastAPI, Query

from sccp.node.models import (
    GameList,
    GamePgn,
    GameView,
    MatchInfo,
    MinerRatingDetail,
    RatingsView,
)
from sccp.node.service import NodeService
from sccp.protocol.models import Transcript


def register(app: FastAPI, service: NodeService) -> None:
    """Attach these routes to ``app``."""

    @app.get("/v1/ratings", response_model=RatingsView, tags=["chess"])
    def ratings(limit: int = Query(default=100, ge=1, le=1000)) -> RatingsView:
        """List miner ratings, strongest first, capped by ``limit``.

        Ratings are derived from proven games on the adopted chain, not from
        relay claims, so the list is deterministic for a given tip.
        """
        return service.ratings(limit=limit)

    @app.get("/v1/ratings/{address}", response_model=MinerRatingDetail, tags=["chess"])
    def miner_rating(address: str) -> MinerRatingDetail:
        """Return one miner's rating, games played and per-opponent record.

        An address that has never proven a game is a ``404``: an unrated miner
        has no rating to report. A malformed or foreign-network address is a
        ``400`` before any lookup.
        """
        return service.miner_rating(address)

    @app.get("/v1/games", response_model=GameList, tags=["chess"])
    def games(
        limit: int = Query(default=25, ge=1, le=200),
        before_height: int | None = Query(default=None, ge=0),
        before_game_hash: str | None = Query(default=None, min_length=1),
    ) -> GameList:
        """List proven wins newest first with a paging cursor.

        Only a decisive game becomes a ``WinProof``, so this is the archive of
        wins: draws are not proofs and are never listed. ``wins_only`` is always
        true and is the route's contract, not a filter.

        ``before_height`` and ``before_game_hash`` page through games at the same
        block tied on height, so an explorer never skips or repeats a game at a
        boundary. Settled games carry an on-chain proof and pooled proofs appear
        first on the first page. ``total`` and ``pending`` describe every game
        this node knows, not just the rows returned by this call.
        """
        return service.games(
            limit=limit,
            before_height=before_height,
            before_game_hash=before_game_hash,
        )

    @app.get("/v1/games/{game_hash}", response_model=GameView, tags=["chess"])
    def game(game_hash: str) -> GameView:
        """Return one proven game by its 32-byte lowercase hex hash.

        The view names both miners, the result, the block that carries the proof
        and the transcript digest. Unknown hashes are a ``404``.
        """
        return service.game(game_hash)

    @app.get("/v1/games/{game_hash}/pgn", response_model=GamePgn, tags=["chess"])
    def game_pgn(game_hash: str) -> GamePgn:
        """Return one proven game as a PGN document.

        The PGN is rebuilt from the certified transcript, so it is the same
        record the proofs cover rather than a client-supplied string. Unknown
        hashes are a ``404``.
        """
        return service.game_pgn(game_hash)

    @app.get("/v1/matches/{match_id}", response_model=MatchInfo, tags=["chess"])
    def match(match_id: str) -> MatchInfo:
        """Return a relay match visible to this node, by match id.

        The node keeps matches it was told about through gossip or its own
        sessions; an id it has never seen is a ``404``. This is not consensus
        data and may lag the relay.
        """
        return service.match(match_id)

    @app.get("/v1/matches/{match_id}/transcript", response_model=Transcript, tags=["chess"])
    def transcript(match_id: str) -> Transcript:
        """Return the certified transcript for one match id.

        The transcript is the co-signed move record a proof is built from; a
        match without one is a ``404``. Unknown fields are omitted by the model,
        so the response is exactly the wire transcript.
        """
        return service.transcript(match_id)
