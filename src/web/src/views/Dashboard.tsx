/**
 * Overview: the chain at a glance.
 *
 * Everything here comes from documents the node already serves: the epoch shown
 * is the tip block's own `epoch`, not `height / epoch_length`, so a parameter
 * change cannot make the explorer disagree with the chain it is reading. The
 * token table is the one exception: it applies each variant's published subsidy
 * schedule to the current height to show the reward the next proof can mint.
 */

import type { ReactNode } from "react";
import { StyleSheet, useWindowDimensions, View } from "react-native";
import { Divider, Text } from "react-native-paper";

import { fetchBlocks, fetchGames, fetchPolicy } from "../api";
import { BlockTable, StatCard } from "../components/BlockTable";
import { FailureNotice, KeyValue, Loading, Section } from "../components/Chrome";
import { GameTable } from "../components/GameTable";
import { TokenLookup } from "../components/TokenLookup";
import { TokenTable } from "../components/TokenTable";
import { formatAge, formatAmount, formatBytes, formatInteger } from "../lib/format";
import { useNode } from "../node";
import { useTokenRegistry } from "../useTokenRegistry";
import { useNow, useResource } from "../useResource";

export function Dashboard(): ReactNode {
  const { status, params } = useNode();
  const registry = useTokenRegistry();
  const blocks = useResource((signal) => fetchBlocks({ limit: 6, signal }), [], { pollMs: 5000 });
  const games = useResource((signal) => fetchGames({ signal }), [], { pollMs: 8000 });
  const policy = useResource((signal) => fetchPolicy(signal), []);
  const now = useNow(1000);
  const { width } = useWindowDimensions();
  const wide = width >= 720;

  const tip = blocks.data?.blocks[0];
  const tokens = registry.tokens;
  const network = status.data?.network ?? null;
  const reserve = status.data?.onboarding_reserve_balance;

  return (
    <>
      <View style={styles.hero}>
        <Text variant="headlineMedium" style={styles.heroTitle}>
          A chess chain
        </Text>
        <Text variant="bodyLarge" style={styles.heroBody}>
          In ZQWX the work that seals a block is a chess game. Two seated miners play an opening from the
          epoch&apos;s book, both sign every move, and the winner signs the result. The proof they produce is
          what a block commits to.
        </Text>
      </View>

      {status.error !== undefined && <FailureNotice error={status.error} />}

      <View style={styles.stats}>
        <StatCard
          label="Height"
          value={status.data === undefined ? "-" : formatInteger(status.data.height)}
          hint={tip === undefined ? undefined : `sealed ${formatAge(tip.timestamp, now)}`}
        />
        <StatCard
          label="Epoch"
          value={tip === undefined ? "-" : formatInteger(tip.epoch)}
          hint={params.data === undefined ? undefined : `${params.data.epoch_length} blocks long`}
        />
        <StatCard
          label="Peers"
          value={status.data === undefined ? "-" : formatInteger(status.data.peers)}
          hint={status.data?.syncing === true ? "syncing" : "in sync"}
        />
        <StatCard
          label="Mempool"
          value={
            status.data === undefined
              ? "-"
              : `${status.data.mempool.transactions} tx / ${status.data.mempool.proofs} proofs`
          }
          hint="waiting for the next block"
        />
        {wide && (
          <StatCard
            label="Difficulty"
            value={tip === undefined ? "-" : `${tip.wins_required} wins / ${tip.seal_bits} bits`}
            hint="at the tip"
          />
        )}
        {wide && (
          <StatCard
            label="Block reward"
            value={params.data === undefined ? "-" : formatAmount(params.data.subsidy)}
            hint={params.data === undefined ? undefined : `${params.data.coinbase_maturity}-block maturity`}
          />
        )}
        <StatCard
          label="Burned"
          value={status.data === undefined ? "-" : formatAmount(status.data.burned)}
          hint="fee burns and slashes"
        />
        <StatCard
          label="Reserve"
          value={reserve === undefined ? "-" : formatAmount(reserve)}
          hint="onboarding fee escrow"
        />
      </View>

      {status.data !== undefined && params.data !== undefined && (
        <Section
          title="Tokens"
          subtitle="one token per variant; totals exclude fees, and native ZQWX remains the fee currency"
        >
          {registry.registered.error !== undefined && (
            <FailureNotice error={registry.registered.error} />
          )}
          <TokenTable tokens={tokens} status={status.data} tip={tip} />
          <TokenLookup
            network={network}
            approved={registry.approved}
            onApprove={registry.approve}
            onUnapprove={registry.unapprove}
          />
        </Section>
      )}

      <Divider />

      <Section title="Latest blocks" subtitle="newest first, one row per sealed block">
        {blocks.error !== undefined ? (
          <FailureNotice error={blocks.error} />
        ) : blocks.data === undefined ? (
          <Loading />
        ) : (
          <BlockTable blocks={blocks.data.blocks} />
        )}
      </Section>

      <Section title="Recent games" subtitle="settled proofs and the ones still waiting in the mempool">
        {games.error !== undefined ? (
          <FailureNotice error={games.error} />
        ) : games.data === undefined ? (
          <Loading />
        ) : (
          <GameTable games={games.data.games.slice(0, 6)} />
        )}
      </Section>

      <Section
        title="This node's policy"
        subtitle="what it holds and how fast it accepts writes -- policy, not consensus"
      >
        {policy.error !== undefined ? (
          <FailureNotice error={policy.error} />
        ) : policy.data === undefined ? (
          <Loading />
        ) : (
          <>
            <KeyValue label="Pending transactions">{cap(policy.data.max_mempool_bytes)}</KeyValue>
            <KeyValue label="Pending proofs">{cap(policy.data.max_proof_bytes)}</KeyValue>
            <KeyValue label="One sender may queue">
              {policy.data.max_pending_per_sender <= 0
                ? "unbounded pending transactions"
                : `${formatInteger(policy.data.max_pending_per_sender)} transactions`}
            </KeyValue>
            <KeyValue label="Fee floor">
              {policy.data.fee_per_byte === 0
                ? `${formatAmount(policy.data.min_fee)} (consensus minimum)`
                : `${policy.data.fee_per_byte} per byte, on top of ${formatAmount(policy.data.min_fee)}`}
            </KeyValue>
            <KeyValue label="Largest request body">
              {formatBytes(policy.data.max_request_bytes)}
            </KeyValue>
            <KeyValue label="Writes per client">
              {`${policy.data.write_rate_per_second}/s, burst ${formatInteger(policy.data.write_burst)}`}
            </KeyValue>
          </>
        )}
      </Section>
    </>
  );
}

/** A pool cap, or "unbounded" for the node's `0`. */
function cap(value: number): string {
  return value <= 0 ? "unbounded" : formatBytes(value);
}

const styles = StyleSheet.create({
  hero: { gap: 8, paddingTop: 8, maxWidth: 760 },
  heroTitle: { fontWeight: "600" },
  heroBody: { opacity: 0.8 },
  stats: { flexDirection: "row", flexWrap: "wrap", gap: 12 },
  muted: { opacity: 0.66 },
});
