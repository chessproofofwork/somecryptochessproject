/**
 * The node API client.
 *
 * The explorer talks to `/v1/...` on whatever origin served it: `sccp node run
 * --web` mounts the built bundle on the node itself, and the Vite dev server
 * proxies `/v1` to `SCCP_NODE`. `VITE_SCCP_API` overrides both, which is what a
 * hosted static build uses to point at a remote node.
 *
 * Every response is typed in `types.ts`; nothing here guesses at a shape.
 */

import type {
  AccountView,
  BlockList,
  BlockView,
  BridgeView,
  CancelView,
  DifficultyView,
  EpochView,
  FaucetView,
  GameList,
  GamePgn,
  GameView,
  HtlcList,
  HtlcView,
  MatchInfo,
  MempoolView,
  MinerRatingDetail,
  NetworkParams,
  NodePolicy,
  NodeStatus,
  OrderAccepted,
  OrderCancelled,
  OrderDetail,
  OrderList,
  OrderView,
  PoolList,
  PoolView,
  ProofAccepted,
  RatingsView,
  TakeAccepted,
  TakeView,
  TokenList,
  TokenOverview,
  TokenView,
  TransactionRecord,
  Transcript,
  TxAccepted,
  WinProof,
} from "./types";
import type { WireTransaction } from "./lib/tx";

/** Base URL with any trailing slash removed; empty means "same origin". */
export const API_BASE: string = (import.meta.env.VITE_SCCP_API ?? "").replace(/\/+$/, "");

/** An API call failed; `status` is the HTTP status, or 0 for a transport error. */
export class ApiError extends Error {
  override name = "ApiError";

  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message);
  }
}

/** The node answered 404; views render this as "not found", not as a fault. */
export class NotFoundError extends ApiError {
  override name = "NotFoundError";

  constructor(message: string) {
    super(message, 404);
  }
}

interface RequestOptions {
  signal?: AbortSignal;
  method?: "GET" | "POST";
  body?: unknown;
}

/** Pull the node's error text out of a FastAPI error body. */
function describeFailure(body: unknown, status: number): string {
  if (typeof body === "object" && body !== null && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      const parts = detail.map((item) => {
        if (typeof item === "object" && item !== null && "msg" in item) {
          const { msg, loc } = item as { msg: unknown; loc?: unknown };
          const where = Array.isArray(loc) ? loc.join(".") : "";
          return where ? `${where}: ${String(msg)}` : String(msg);
        }
        return String(item);
      });
      return parts.join("; ");
    }
  }
  return `request failed with HTTP ${status}`;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { signal, method = "GET", body } = options;
  let response: Response;
  try {
    response = await fetch(`${API_BASE}${path}`, {
      method,
      signal,
      headers: body === undefined ? undefined : { "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (error) {
    if (error instanceof DOMException && error.name === "AbortError") throw error;
    throw new ApiError(`cannot reach the node at ${API_BASE === "" ? "this origin" : API_BASE}`, 0);
  }
  const payload = await response.json().catch(() => undefined);
  if (!response.ok) {
    const message = describeFailure(payload, response.status);
    if (response.status === 404) throw new NotFoundError(message);
    throw new ApiError(message, response.status);
  }
  return payload as T;
}

/** `GET /v1/status`: height, tip, peers, pool sizes. */
export function fetchStatus(signal?: AbortSignal): Promise<NodeStatus> {
  return request<NodeStatus>("/v1/status", { signal });
}

/** `GET /v1/params`: the network's consensus constants. */
export function fetchParams(signal?: AbortSignal): Promise<NetworkParams> {
  return request<NetworkParams>("/v1/params", { signal });
}

/** `GET /v1/blocks`: the newest blocks, tip first. */
export function fetchBlocks(
  options: { limit?: number; beforeHeight?: number; signal?: AbortSignal } = {},
): Promise<BlockList> {
  const query = new URLSearchParams();
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  if (options.beforeHeight !== undefined) query.set("before_height", String(options.beforeHeight));
  const suffix = query.size === 0 ? "" : `?${query.toString()}`;
  return request<BlockList>(`/v1/blocks${suffix}`, { signal: options.signal });
}

/** `GET /v1/blocks/{height-or-hash}`: one block plus its position. */
export function fetchBlock(reference: string | number, signal?: AbortSignal): Promise<BlockView> {
  return request<BlockView>(`/v1/blocks/${encodeURIComponent(String(reference))}`, { signal });
}

/** `GET /v1/games`: decisive wins only, pending first, then newest settle first. */
export function fetchGames(
  options: {
    limit?: number;
    beforeHeight?: number;
    beforeGameHash?: string;
    signal?: AbortSignal;
  } = {},
): Promise<GameList> {
  const query = new URLSearchParams();
  if (options.limit !== undefined) query.set("limit", String(options.limit));
  if (options.beforeHeight !== undefined) {
    query.set("before_height", String(options.beforeHeight));
  }
  // Height alone cannot separate two proofs settled in one block; the hash is
  // the node's tie-break, so pages that hit a block boundary stay exact.
  if (options.beforeGameHash !== undefined) {
    query.set("before_game_hash", options.beforeGameHash);
  }
  const suffix = query.size === 0 ? "" : `?${query.toString()}`;
  return request<GameList>(`/v1/games${suffix}`, { signal: options.signal });
}

/** `GET /v1/games/{game_hash}`: one game's settlement state. */
export function fetchGame(gameHash: string, signal?: AbortSignal): Promise<GameView> {
  return request<GameView>(`/v1/games/${encodeURIComponent(gameHash)}`, { signal });
}

/** `GET /v1/games/{game_hash}/pgn`: the move text the proof carries. */
export function fetchGamePgn(gameHash: string, signal?: AbortSignal): Promise<GamePgn> {
  return request<GamePgn>(`/v1/games/${encodeURIComponent(gameHash)}/pgn`, { signal });
}

/** `GET /v1/matches/{match_id}`: seats, certificate and transcript. */
export function fetchMatch(matchIdText: string, signal?: AbortSignal): Promise<MatchInfo> {
  return request<MatchInfo>(`/v1/matches/${encodeURIComponent(matchIdText)}`, { signal });
}

/** `GET /v1/matches/{match_id}/transcript`: the signed record of one match. */
export function fetchTranscript(matchIdText: string, signal?: AbortSignal): Promise<Transcript> {
  return request<Transcript>(`/v1/matches/${encodeURIComponent(matchIdText)}/transcript`, {
    signal,
  });
}

/** `GET /v1/mempool`: ids waiting for a block. */
export function fetchMempool(signal?: AbortSignal): Promise<MempoolView> {
  return request<MempoolView>("/v1/mempool", { signal });
}

/** `GET /v1/transactions/{txid}`: pending in the pool, or mined into a block. */
export function fetchTransaction(
  txid: string,
  signal?: AbortSignal,
): Promise<TransactionRecord> {
  return request<TransactionRecord>(`/v1/transactions/${encodeURIComponent(txid)}`, { signal });
}

/** `GET /v1/accounts/{address}`: balances, nonce and registration. */
export function fetchAccount(address: string, signal?: AbortSignal): Promise<AccountView> {
  return request<AccountView>(`/v1/accounts/${encodeURIComponent(address)}`, { signal });
}

/** `GET /v1/tokens`: chain-registered variant tokens and their issuance. */
export function fetchTokens(signal?: AbortSignal): Promise<TokenList> {
  return request<TokenList>("/v1/tokens", { signal });
}

/** `GET /v1/tokens/{reference}`: one token by ticket, token id, name or ticker. */
export function fetchToken(reference: string, signal?: AbortSignal): Promise<TokenView> {
  return request<TokenView>(`/v1/tokens/${encodeURIComponent(reference)}`, { signal });
}

/** `GET /v1/tokens/{reference}/overview`: issuance, holders, transactions, miners. */
export function fetchTokenOverview(
  reference: string,
  options: { transactionLimit?: number; signal?: AbortSignal } = {},
): Promise<TokenOverview> {
  const { transactionLimit, signal } = options;
  const suffix =
    transactionLimit === undefined ? "" : `?transaction_limit=${encodeURIComponent(String(transactionLimit))}`;
  return request<TokenOverview>(`/v1/tokens/${encodeURIComponent(reference)}/overview${suffix}`, {
    signal,
  });
}

/** `GET /v1/pools`: every DEX pool and its LP share ledger. */
export function fetchPools(signal?: AbortSignal): Promise<PoolList> {
  return request<PoolList>("/v1/pools", { signal });
}

/** `GET /v1/pools/{pool_id}`: one DEX pool. */
export function fetchPool(poolId: string, signal?: AbortSignal): Promise<PoolView> {
  return request<PoolView>(`/v1/pools/${encodeURIComponent(poolId)}`, { signal });
}

/** `GET /v1/bridge`: the Ethereum environment paired with this SCCP network. */
export function fetchBridge(signal?: AbortSignal): Promise<BridgeView> {
  return request<BridgeView>("/v1/bridge", { signal });
}

/** `GET /v1/htlcs`: SCCP HTLCs by participant or hashlock. */
export function fetchHtlcs(
  filters: { address?: string; hashlock?: string } = {},
  signal?: AbortSignal,
): Promise<HtlcList> {
  const query = new URLSearchParams();
  if (filters.address) query.set("address", filters.address);
  if (filters.hashlock) query.set("hashlock", filters.hashlock);
  const encoded = query.toString();
  return request<HtlcList>(`/v1/htlcs${encoded === "" ? "" : `?${encoded}`}`, { signal });
}

/** `GET /v1/htlcs/{htlc_id}`: one ZQWX lock. */
export function fetchHtlc(htlcId: string, signal?: AbortSignal): Promise<HtlcView> {
  return request<HtlcView>(`/v1/htlcs/${encodeURIComponent(htlcId)}`, { signal });
}

/** `GET /v1/orders`: open sell-ZQWX orders. */
export function fetchOrders(
  filters: { makerSccp?: string } = {},
  signal?: AbortSignal,
): Promise<OrderList> {
  const query = new URLSearchParams();
  if (filters.makerSccp) query.set("maker_sccp", filters.makerSccp);
  const encoded = query.toString();
  return request<OrderList>(`/v1/orders${encoded === "" ? "" : `?${encoded}`}`, { signal });
}

/** `GET /v1/orders/{order_id}`: an order and its take, if one exists. */
export function fetchOrder(orderId: string, signal?: AbortSignal): Promise<OrderDetail> {
  return request<OrderDetail>(`/v1/orders/${encodeURIComponent(orderId)}`, { signal });
}

/** `POST /v1/orders`: publish a signed sell-ZQWX order. */
export function submitOrder(
  order: Omit<OrderView, "order_id">,
  signal?: AbortSignal,
): Promise<OrderAccepted> {
  return request<OrderAccepted>("/v1/orders", { method: "POST", body: order, signal });
}

/** `POST /v1/orders/{order_id}/takes`: announce a locked ETH leg. */
export function submitTake(
  orderId: string,
  take: Omit<TakeView, "take_id">,
  signal?: AbortSignal,
): Promise<TakeAccepted> {
  return request<TakeAccepted>(`/v1/orders/${encodeURIComponent(orderId)}/takes`, {
    method: "POST",
    body: take,
    signal,
  });
}

/** `POST /v1/orders/{order_id}/cancels`: withdraw an untaken order. */
export function submitCancel(
  orderId: string,
  cancel: CancelView,
  signal?: AbortSignal,
): Promise<OrderCancelled> {
  return request<OrderCancelled>(`/v1/orders/${encodeURIComponent(orderId)}/cancels`, {
    method: "POST",
    body: cancel,
    signal,
  });
}

/** `GET /v1/policy`: this node's mempool bounds, fee floor and write limits. */
export function fetchPolicy(signal?: AbortSignal): Promise<NodePolicy> {
  return request<NodePolicy>("/v1/policy", { signal });
}

/** `GET /v1/difficulty`: the current target and its retarget history. */
export function fetchDifficulty(signal?: AbortSignal): Promise<DifficultyView> {
  return request<DifficultyView>("/v1/difficulty", { signal });
}

/** `GET /v1/ratings`: Glicko-2 ratings replayed from settled proofs. */
export function fetchRatings(signal?: AbortSignal): Promise<RatingsView> {
  return request<RatingsView>("/v1/ratings", { signal });
}

/** `GET /v1/ratings/{address}`: one miner's rating and its history. */
export function fetchMinerRating(
  address: string,
  signal?: AbortSignal,
): Promise<MinerRatingDetail> {
  return request<MinerRatingDetail>(`/v1/ratings/${encodeURIComponent(address)}`, { signal });
}

/** `POST /v1/faucet`: ask the testnet faucet to fund `address`. */
export function requestFaucet(address: string, signal?: AbortSignal): Promise<FaucetView> {
  return request<FaucetView>("/v1/faucet", { method: "POST", body: { address }, signal });
}

/** `GET /v1/epochs/{epoch}`: the beacon, roster, quotas and reveal set. */
export function fetchEpoch(epoch: number, signal?: AbortSignal): Promise<EpochView> {
  return request<EpochView>(`/v1/epochs/${encodeURIComponent(String(epoch))}`, { signal });
}

/** `POST /v1/tx`: hand a signed transaction to the node's mempool. */
export function submitTransaction(
  tx: WireTransaction,
  signal?: AbortSignal,
): Promise<TxAccepted> {
  return request<TxAccepted>("/v1/tx", { method: "POST", body: tx, signal });
}

/** `POST /v1/proofs`: announce a win proof to the node. */
export function submitProof(proof: WinProof, signal?: AbortSignal): Promise<ProofAccepted> {
  return request<ProofAccepted>("/v1/proofs", { method: "POST", body: proof, signal });
}

