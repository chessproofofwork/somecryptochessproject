/**
 * One game: the settlement state, the certificate that opened it and the PGN.
 *
 * The game hash is the identity here, not the match id: `/v1/games/{hash}` is the
 * canonical lookup, and the transcript (seats, opening, both start signatures,
 * the co-signed result) is fetched separately because a node only serves it for
 * matches it has actually seen. The PGN therefore has two sources: the transcript
 * when there is one, and otherwise the proof body in the block that settled the
 * game, which every node that followed the chain still holds.
 */

import type { ReactNode } from "react";
import { StyleSheet, View } from "react-native";
import { Text } from "react-native-paper";

import { fetchGame, fetchGamePgn, fetchTranscript, NotFoundError } from "../api";
import {
  CodeBlock,
  EmptyState,
  FailureNotice,
  KeyValue,
  Link,
  Loading,
  Mono,
  Section,
  StatusPill,
} from "../components/Chrome";
import { formatInteger, formatTimeControl, shortAddress } from "../lib/format";
import { tokenForVariant, variantLabel } from "../lib/assets";
import { tokenHash } from "../router";
import { useResource } from "../useResource";
import { useTokenRegistry } from "../useTokenRegistry";
import type { GameView } from "../types";

export function GameDetail({ gameHash }: { gameHash: string }): ReactNode {
  const registry = useTokenRegistry();
  const game = useResource((signal) => fetchGame(gameHash, signal), [gameHash], { pollMs: 10000 });
  const matchId = game.data?.match_id ?? undefined;
  const transcript = useResource(
    async (signal) => {
      if (matchId === undefined) return undefined;
      try {
        return await fetchTranscript(matchId, signal);
      } catch {
        // A node only caches transcripts for matches it has seen; that is not a
        // failure of this page, so the rest of the game still renders.
        return undefined;
      }
    },
    [matchId],
  );
  const seenPgn = transcript.data?.pgn;
  const proofPgn = useResource(
    async (signal) => {
      // The transcript already carries the PGN; ask the node for the proof's
      // copy only when it does not, which is the case for a node that followed
      // the chain without caching the match.
      if (seenPgn !== undefined) return undefined;
      try {
        return await fetchGamePgn(gameHash, signal);
      } catch (error) {
        // Settled on a node that snapshotted the block away: the game exists,
        // the body does not. The section says so rather than failing the page.
        if (error instanceof NotFoundError) return undefined;
        throw error;
      }
    },
    [gameHash, seenPgn],
  );

  if (game.error !== undefined) return <FailureNotice error={game.error} />;
  if (game.data === undefined) return <Loading />;

  const view = game.data;
  const seen = transcript.data;
  const certificate = seen?.certificate;
  const result = seen?.result;
  const pgn = seen?.pgn ?? proofPgn.data?.pgn;
  const token = tokenForVariant(registry.tokens, view.variant);

  return (
    <>
      <View style={styles.titleRow}>
        <View style={styles.titleBlock}>
          <Text variant="headlineSmall">Decisive game</Text>
          <Mono copy>{view.game_hash}</Mono>
        </View>
        <View style={styles.titleActions}>
          <StatusPill label={phaseLabel(view)} tone={phaseTone(view)} />
          <Mono copy>{view.winner === null ? "winner unknown" : shortAddress(view.winner)}</Mono>
        </View>
      </View>

      <Section title="Settlement" subtitle="where the proof stands on this node">
        <KeyValue label="Variant" mono>
          {`${variantLabel(view.variant)} · ${view.variant}`}
        </KeyValue>
        <KeyValue label="Token">
          {token !== undefined && !token.native ? (
            <Link href={tokenHash(token.variant)}>
              {token.symbol} · {token.name}
            </Link>
          ) : view.variant === "standard" ? (
            "native ZQWX"
          ) : (
            <Link href={tokenHash(view.variant)} mono>
              {view.variant}
            </Link>
          )}
        </KeyValue>
        <KeyValue label="Winner">
          {view.winner === null ? (
            "unknown"
          ) : (
            <Link href={`#/accounts/${view.winner}`} mono>
              {view.winner}
            </Link>
          )}
        </KeyValue>
        <KeyValue label="Block">
          {view.height === null ? (
            "not mined yet"
          ) : (
            <Link href={`#/blocks/${view.height}`} mono>
              #{formatInteger(view.height)}
            </Link>
          )}
        </KeyValue>
        <KeyValue label="Proof id">{view.proof_id === null ? "-" : <Mono copy>{view.proof_id}</Mono>}</KeyValue>
        <KeyValue label="Match">{view.match_id === null ? "-" : <Mono copy>{view.match_id}</Mono>}</KeyValue>
      </Section>

      {certificate !== undefined && (
        <Section title="Certificate" subtitle="the signed start-of-match commitment">
          <KeyValue label="Epoch / round" mono>
            {`${certificate.epoch} / ${certificate.round}`}
          </KeyValue>
          <KeyValue label="Variant" mono>
            {`${variantLabel(certificate.variant)} · ${certificate.variant}`}
          </KeyValue>
          <KeyValue label="Start position">
            <Mono copy>{certificate.opening.start_fen}</Mono>
          </KeyValue>
          <KeyValue label="White">
            <Link href={`#/accounts/${certificate.white}`} mono>
              {certificate.white}
            </Link>
          </KeyValue>
          <KeyValue label="Black">
            <Link href={`#/accounts/${certificate.black}`} mono>
              {certificate.black}
            </Link>
          </KeyValue>
          <KeyValue label="Opening">
            {`${certificate.opening.book_version} #${certificate.opening.line_id}: ${certificate.opening.moves.join(" ")}`}
          </KeyValue>
          <KeyValue label="Engines">
            {`${certificate.engine_white} vs ${certificate.engine_black}`}
          </KeyValue>
          <KeyValue label="Time control">
            {formatTimeControl(
              certificate.time_control.initial_ms,
              certificate.time_control.increment_ms,
              certificate.time_control.delay_ms ?? 0,
            )}
          </KeyValue>
          <KeyValue label="Start signatures">
            <CodeBlock>{JSON.stringify(certificate.start_signatures, null, 2)}</CodeBlock>
          </KeyValue>
        </Section>
      )}

      {result !== undefined && (
        <Section title="Result" subtitle="both seats sign over the game hash, never the moves">
          <KeyValue label="Outcome" mono>
            {`${result.result} by ${result.termination}, ${result.plies} plies`}
          </KeyValue>
          <KeyValue label="Result signatures">
            <CodeBlock>{JSON.stringify(result.result_signatures, null, 2)}</CodeBlock>
          </KeyValue>
        </Section>
      )}

      <Section title="PGN" subtitle={pgnSubtitle(seen !== undefined, pgn !== undefined)}>
        {pgn === undefined ? (
          proofPgn.loading ? (
            <Loading />
          ) : (
            <EmptyState>No PGN available for this game</EmptyState>
          )
        ) : (
          <CodeBlock fullHeight>{pgn}</CodeBlock>
        )}
      </Section>
    </>
  );
}

/** Where the move text came from, or why this node cannot show it. */
function pgnSubtitle(fromTranscript: boolean, pgnKnown: boolean): string {
  if (fromTranscript) return "as replayed during verification";
  if (pgnKnown) return "from the proof body, the record that settled the game";
  return "this node holds no block body for this game";
}

/** Settlement state as a pill label. */
function phaseLabel(view: GameView): string {
  if (view.in_mempool) return "pending";
  return "settled";
}

/** And as a pill colour. */
function phaseTone(view: GameView): "good" | "warn" | "bad" | "info" | "neutral" {
  if (view.in_mempool) return "warn";
  return "good";
}

const styles = StyleSheet.create({
  titleRow: {
    flexDirection: "row",
    alignItems: "flex-start",
    justifyContent: "space-between",
    gap: 12,
    flexWrap: "wrap",
  },
  titleBlock: { gap: 4, flexShrink: 1 },
  titleActions: { flexDirection: "row", alignItems: "center", gap: 10, flexWrap: "wrap" },
});
