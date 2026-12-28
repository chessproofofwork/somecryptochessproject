/**
 * Wire types for the node API (PROTOCOL.md section 14).
 *
 * These mirror `sccp/node/models.py` field for field, but only where the UI reads
 * them; the node is the authority and the explorer never invents a field. Every
 * response carries `network`, which the shell compares against `/v1/status` so a
 * tab left open across a network switch says so instead of mixing chains.
 */

export type Color = "white" | "black";
export type ResultValue = "1-0" | "0-1" | "1/2-1/2";
export type TerminationValue = "checkmate" | "draw" | "resignation" | "time_forfeit";

/** A network-defined chess variant, e.g. `standard` or `chess960`. */
export type VariantName = string;

/** One variant and the asset its settled proofs mint (`GET /v1/params`). */
/** One later stage of a multi-period time control. */
export interface TimeControlPeriod {
  /** Length of this period in full moves. */
  moves: number;
  /** Time added to both clocks when the period starts, in milliseconds. */
  initial_ms: number;
  increment_ms: number;
  delay_ms: number;
}

export interface VariantParams {
  name: VariantName;
  rules: string;
  ruleset?: string | null;
  /** Pinned token start position; absent when the ruleset owns the start. */
  start_fen?: string | null;
  /** `null` for standard chess: its proofs mint native ZQWX. */
  asset: string | null;
  /** Registration serial a chain-registered token claimed (16-hex or short). */
  ticket?: string | null;
  symbol: string;
  display_name: string;
  decimals: number;
  subsidy: number;
  halving_interval: number | null;
  max_supply: number | null;
  min_plies: number;
  opening_book: string;
  /** Canonical SAN opening lines this token accepts, if it declares its own. */
  openings?: string[][];
  /** Main time each seat starts with, in milliseconds. */
  time_control_initial_ms: number;
  /** Time added after every move, in milliseconds. */
  time_control_increment_ms: number;
  /** Free time at the start of every move, in milliseconds. */
  time_control_delay_ms?: number;
  /** Full moves in the first period; `null` for a plain sudden-death control. */
  time_control_first_moves?: number | null;
  /** Later periods, in order; empty for a plain sudden-death control. */
  time_control_periods?: TimeControlPeriod[];
}

/** `GET /v1/tokens`: one chain-registered token and its issuance. */
export interface TokenView {
  /** Internal variant key (`token-<ticket>`), not the display name. */
  name: string;
  /** Registration serial; absent on chains that predate tickets. */
  ticket: string | null;
  network: string;
  /** The immutable asset id, also accepted as the token's lookup id. */
  asset: string;
  token_id: string;
  /** Whether the node operator approved this token for wallet display. */
  approved: boolean;
  symbol: string;
  display_name: string;
  rules: string;
  ruleset: string | null;
  /** Pinned token start position; `null` when the ruleset owns the start. */
  start_fen: string | null;
  decimals: number;
  subsidy: number;
  initial_supply: number;
  halving_interval: number | null;
  max_supply: number | null;
  min_plies: number;
  opening_book: string;
  openings: string[][];
  time_control_initial_ms: number;
  time_control_increment_ms: number;
  time_control_delay_ms: number;
  time_control_first_moves: number | null;
  time_control_periods: TimeControlPeriod[];
  owner: string;
  registered_at_height: number;
  minted: number;
}

export interface TokenList {
  network: string;
  tokens: TokenView[];
}

/** One wallet on a token's holder list (`GET /v1/tokens/{reference}/overview`). */
export interface TokenHolderView {
  address: string;
  /** Spendable base units. */
  balance: number;
  /** Coinbase value that has not matured yet, in base units. */
  immature: number;
  /** `balance + immature`. */
  total: number;
}

/** One confirmed transaction that created, moved, traded or locked a token. */
export interface TokenTransactionView {
  txid: string;
  height: number;
  block_hash: string;
  type: string;
  /** Wire spelling of the transaction sender. */
  from: string;
  fee: number;
  payload: Record<string, unknown>;
}

/** One miner whose blocks carried a token's proofs. */
export interface TokenMinerView {
  address: string;
  /** Blocks this miner sealed that carried the token's variant. */
  proofs: number;
  /** Games this address won in the token's variant. */
  wins: number;
}

/**
 * `GET /v1/tokens/{reference}/overview`: a token plus the chain activity the
 * explorer's token page shows. Holders and miners are the node's top ten.
 */
export interface TokenOverview {
  network: string;
  token: TokenView;
  holders: TokenHolderView[];
  holder_count: number;
  transactions: TokenTransactionView[];
  transaction_total: number;
  miners: TokenMinerView[];
}

export interface MempoolStatus {
  transactions: number;
  proofs: number;
}

export interface NodeStatus {
  network: string;
  protocol_version: number;
  height: number;
  tip_hash: string;
  genesis_hash: string;
  peers: number;
  syncing: boolean;
  mempool: MempoolStatus;
  /** Native ZQWX minted so far, including transaction fees, in base units. */
  minted: number;
  /**
   * Native ZQWX created by genesis allocations and block subsidies only.
   *
   * Older nodes omit this field; the UI falls back to `minted`.
   */
  minted_subsidy?: number;
  /** Native ZQWX destroyed by fee burns, timeout forfeitures and equivocation slashes. */
  burned?: number;
  /**
   * Native ZQWX accrued in the protocol-owned onboarding reserve, the fee escrow
   * that pays newcomers' first transactions.
   *
   * Older nodes omit this field.
   */
  onboarding_reserve_balance?: number;
  /** Highest epoch-boundary block finalised by 2/3 finality-weight attestations. */
  finalized_height?: number;
  /** The signed checkpoint hash at `finalized_height`, without its finality set. */
  finalized_hash?: string;
  /** `height - finalized_height`: how far finality trails the tip. */
  finality_lag?: number;
  /** Asset id -> minted base units for every non-native variant token. */
  minted_assets: Record<string, number>;
}

export interface NetworkParams {
  network_id: string;
  address_hrp: string;
  genesis_timestamp: number | null;
  epoch_length: number;
  rounds_per_epoch: number;
  availability_lead: number;
  lag_grace_ms: number;
  clock_witness_quorum: number;
  wins_required: number;
  k_min: number;
  k_max: number;
  claim_window: number;
  seal_bits: number;
  target_block_seconds: number;
  retarget_interval: number;
  subsidy: number;
  halving_interval: number | null;
  max_supply: number | null;
  coinbase_maturity: number;
  min_fee: number;
  /** Constant-product swap fee in basis points, paid to liquidity providers. */
  dex_fee_bps: number;
  min_plies: number;
  /** Standard (native ZQWX) time control: main time each seat starts with. */
  standard_time_control_initial_ms: number;
  /** Standard (native ZQWX) time control: time added after every move. */
  standard_time_control_increment_ms: number;
  /** Standard (native ZQWX) time control: free time at the start of a move. */
  standard_time_control_delay_ms: number;
  max_plies: number;
  nodes_per_move: number;
  book_version: string;
  /**
   * The variant list a node declared before 0.80.7. Current nodes omit it:
   * standard chess is the one variant a network declares, and every other token
   * -- C960 included -- is a chain registration `GET /v1/tokens` reports.
   */
  variants?: VariantParams[];
  max_block_bytes: number;
  max_pgn_bytes: number;
  max_tx_bytes: number;
  genesis_hash: string | null;
  mempool_ttl_blocks: number;
  snapshot_interval: number;
  reorg_depth: number;
}

export interface BlockSummary {
  hash: string;
  parent_hash: string;
  height: number;
  timestamp: number;
  epoch: number;
  miner: string;
  transactions: number;
  proofs: number;
  /** Proof count per variant, e.g. `{standard: 1, chess960: 0}` omitted when empty. */
  variants: Record<string, number>;
  wins_required: number;
  seal_bits: number;
}

export interface BlockList {
  network: string;
  tip_height: number;
  blocks: BlockSummary[];
}

export interface FinalityAttestation {
  network: string;
  height: number;
  block_hash: string;
  signer: string;
  signature: string;
}

export interface FinalitySet {
  height: number;
  block_hash: string;
  attestations: FinalityAttestation[];
}

export interface BlockHeader {
  version: number;
  network: string;
  height: number;
  prev_hash: string;
  merkle_root: string;
  state_root: string;
  roster_root: string;
  timestamp: number;
  epoch: number;
  beacon_hash: string;
  /** Set only on the block that opens an epoch on a drand network (section 6). */
  drand_round?: number | null;
  drand_signature?: string | null;
  /** Epoch-boundary attestations carried by a later block, when any. */
  finality?: FinalitySet | null;
  wins_required: number;
  seal_bits: number;
  seal_nonce: number;
  miner: string;
}

export interface Transaction {
  network: string;
  type: string;
  from: string;
  nonce: number;
  fee: number;
  payload: Record<string, unknown>;
  signature: string | null;
}

export interface SignedMove {
  network: string;
  match_id: string;
  seat: string;
  ply: number;
  san: string;
  signature: string;
}

export interface OpeningRef {
  book_version: string;
  line_id: number;
  hash: string;
  moves: string[];
  start_fen: string;
  variant: VariantName;
}

export interface TimeControl {
  initial_ms: number;
  increment_ms: number;
  /** Optional for old nodes and v1 vectors; omitted means no delay. */
  delay_ms?: number;
}

/** A printable engine fingerprint: the registration's `engine` string, as-is. */
export type EngineFingerprint = string;

export interface MatchCertificate {
  network: string;
  match_id: string;
  epoch: number;
  round: number;
  white: string;
  black: string;
  opening: OpeningRef;
  engine_white: EngineFingerprint;
  engine_black: EngineFingerprint;
  variant: VariantName;
  time_control: TimeControl;
  start_signatures: Record<string, string>;
}

export interface GameResult {
  network: string;
  match_id: string;
  game_hash: string;
  result: ResultValue;
  termination: TerminationValue;
  plies: number;
  /** The folded root of the post-opening move stream (`PROTOCOL.md` 8.5). */
  move_commitment: string;
  result_signatures: Record<string, string>;
}

export interface Transcript {
  certificate: MatchCertificate;
  result: GameResult;
  pgn: string;
}

export interface WinProof {
  network: string;
  proof_id: string;
  game_hash: string;
  match_id: string;
  epoch: number;
  round: number;
  winner: string;
  loser: string;
  winner_seat: Color;
  result: ResultValue;
  termination: TerminationValue;
  plies: number;
  /** The commit-to-the-move-stream root; the result signatures cover it. */
  move_commitment: string;
  low_ply: boolean;
  variant: VariantName;
  opening: OpeningRef;
  pgn: string;
  certificate: MatchCertificate;
  result_signatures: Record<string, string>;
  clock_evidence?: ClockEvidence | null;
  move_evidence?: MoveEvidence | null;
  timeout_claim_id?: string | null;
}

export interface Block {
  header: BlockHeader;
  coinbase: Transaction | null;
  transactions: Transaction[];
  proofs: WinProof[];
}

export interface BlockView {
  network: string;
  hash: string;
  parent_hash: string;
  height: number;
  chain_work: number;
  main_chain: boolean;
  block: Block;
}

/** `GET /v1/transactions/{txid}`: where the node last saw a transaction. */
export interface TransactionRecord {
  txid: string;
  network: string;
  type: string;
  height: number | null;
  in_mempool: boolean;
  block_hash: string | null;
  /** The transaction's decoded payload, so a row can show the movement. */
  body?: Record<string, unknown> | null;
}


export interface GameSummary {
  game_hash: string;
  proof_id: string;
  match_id: string | null;
  epoch: number | null;
  round: number | null;
  winner: string;
  loser: string | null;
  winner_seat: Color | null;
  result: ResultValue | null;
  termination: TerminationValue | null;
  plies: number | null;
  variant: VariantName;
  height: number | null;
  in_mempool: boolean;
  low_ply: boolean;
}

export interface GameList {
  network: string;
  /** Every game this node knows, settled and pending, across all pages. */
  total: number;
  /** The subset of `total` still waiting in the mempool. */
  pending: number;
  /** The archive contract: only decisive wins become proofs. */
  wins_only: boolean;
  games: GameSummary[];
}

export interface GameView {
  game_hash: string;
  network: string;
  proof_id: string | null;
  match_id: string | null;
  winner: string | null;
  variant: VariantName;
  height: number | null;
  in_mempool: boolean;
}

/** `GET /v1/games/{game_hash}/pgn`: the move text the settlement proof carries. */
export interface GamePgn {
  game_hash: string;
  network: string;
  pgn: string;
}

export interface MatchInfo {
  match_id: string;
  network: string;
  epoch: number;
  round: number;
  seats: [string, string];
  variant: VariantName;
  certificate: MatchCertificate | null;
  transcript: Transcript | null;
}

export interface MempoolView {
  network: string;
  transactions: string[];
  proofs: string[];
}

export interface AccountView {
  network: string;
  address: string;
  balance: number;
  immature: number;
  total: number;
  nonce: number;
  engine: string | null;
  /** The variant this account registered for. */
  variant: VariantName;
  /** Asset id -> spendable base units for every non-native token. */
  assets: Record<string, number>;
  /** Asset id -> immature base units, e.g. a C960 block reward. */
  immature_assets: Record<string, number>;
  public_key: string | null;
  banned_until: number;
  /** Whether this address holds a standing, bond-free clock-witness seat. */
  clock_witness: boolean;
  /** SCCP HTLCs this account sent or may claim (`GET /v1/accounts/{address}`). */
  htlcs: HtlcView[];
}

/** One SCCP-side hash time-locked contract. */
export interface HtlcView {
  htlc_id: string;
  network: string;
  sender: string;
  beneficiary: string;
  hashlock: string;
  timelock_height: number;
  amount: number;
  created_at_height: number;
  /** `null` for native ZQWX; a 64-hex asset id otherwise. */
  asset: string | null;
  status: "locked" | "claimed" | "refunded";
  closed_at_height: number | null;
  /** The secret a claim revealed; this is public and opens the Ethereum leg. */
  preimage: string | null;
}

export interface HtlcList {
  network: string;
  htlcs: HtlcView[];
}

/** `GET /v1/bridge`: the Ethereum environment paired with this SCCP network. */
export interface BridgeView {
  network: string;
  eth_chain_id: number;
  eth_chain_name: string;
  eth_explorer_url: string | null;
  eth_rpc_url: string | null;
  eth_htlc_contract: string | null;
  eth_confirmations: number;
  sccp_margin: number;
  configured: boolean;
}

/** One open sell-ZQWX order; fields are signed by the maker's hybrid key. */
export interface OrderView {
  order_id: string;
  network: string;
  maker_sccp: string;
  maker_eth: string;
  give_asset: "ZQWX";
  give_amount: number;
  want_asset: "ETH";
  /** Wei as a decimal string: 18 decimals exceed JavaScript's safe integers. */
  want_amount: string;
  min_sccp_timelock: number;
  expiry: number;
  nonce: number;
  public_key: string;
  signature: string;
}

/** A taker's signed announcement that the ETH leg is locked. */
export interface TakeView {
  take_id: string;
  network: string;
  order_id: string;
  taker_sccp: string;
  taker_eth: string;
  hashlock: string;
  eth_timelock: number;
  sccp_timelock_height: number;
  eth_tx_hash: string;
  nonce: number;
  public_key: string;
  signature: string;
}

export interface OrderList {
  network: string;
  orders: OrderView[];
}

export interface OrderDetail {
  network: string;
  order: OrderView;
  take: TakeView | null;
}

export interface OrderAccepted {
  network: string;
  order_id: string;
  accepted: boolean;
}

export interface TakeAccepted {
  network: string;
  take_id: string;
  accepted: boolean;
}

/** A maker's signed withdrawal; the maker's hybrid key is the authority. */
export interface CancelView {
  network: string;
  order_id: string;
  maker_sccp: string;
  public_key: string;
  signature: string;
}

/** `POST /v1/orders/{order_id}/cancels`: whether this node still held the order. */
export interface OrderCancelled {
  network: string;
  order_id: string;
  /** `false` when the order was already gone; the cancel is still a success. */
  removed: boolean;
}

/** `GET /v1/policy`: this node's admission policy, which is not consensus. */
export interface NodePolicy {
  network: string;
  /** The consensus minimum fee, from `/v1/params`. */
  min_fee: number;
  /** This node's own floor per canonical byte; 0 means only `min_fee` applies. */
  fee_per_byte: number;
  /** Cap on pending transactions in canonical bytes; 0 means unbounded. */
  max_mempool_bytes: number;
  /** Cap on pending proofs in canonical bytes; 0 means unbounded. */
  max_proof_bytes: number;
  /** How many transactions one sender may keep pending; 0 means unbounded. */
  max_pending_per_sender: number;
  /** Largest request body any route accepts. */
  max_request_bytes: number;
  /** Sustained writes per second per client on the expensive routes. */
  write_rate_per_second: number;
  /** Writes one client may make back-to-back before the rate applies. */
  write_burst: number;
  /** Sustained proof reads per second per client on the light-client routes. */
  read_rate_per_second?: number;
  /** Proof reads one client may make back-to-back before the rate applies. */
  read_burst?: number;
}

/** One constant-product liquidity pool (`GET /v1/pools`). */
export interface PoolView {
  pool_id: string;
  network: string;
  /** `null` for native ZQWX; a 64-hex asset id otherwise. */
  asset_a: string | null;
  asset_b: string | null;
  reserve_a: number;
  reserve_b: number;
  total_shares: number;
  /** Swap fee in basis points, paid to liquidity providers. */
  fee_bps: number;
  /** LP address -> pool shares. */
  shares: Record<string, number>;
}

export interface PoolList {
  network: string;
  pools: PoolView[];
}


export interface DifficultyPoint {
  height: number;
  wins_required: number;
  seal_bits: number;
}

export interface DifficultyView {
  network: string;
  height: number;
  wins_required: number;
  seal_bits: number;
  retarget_interval: number;
  retarget_enabled: boolean;
  history: DifficultyPoint[];
}

/** `POST /v1/faucet`: a dispensed grant, already in the mempool. */
export interface FaucetView {
  network: string;
  address: string;
  /** Whole coins, not base units: a grant of 1,000 is 1,000 ZQWX. */
  amount: number;
  txid: string;
}

/** `POST /v1/tx`: the node took a signed transaction into its mempool. */
export interface TxAccepted {
  network: string;
  txid: string;
}

/** `POST /v1/proofs`: the node took a win proof into its mempool. */
export interface ProofAccepted {
  network: string;
  proof_id: string;
}

/** One epoch's beacon and roster (`GET /v1/epochs/{e}`). */
export interface EpochView {
  epoch: number;
  network: string;
  beacon: Beacon | null;
  roster_root: string;
  roster: Record<string, RosterMemberView>;
  availability: Record<string, string>;
  quotas: Record<string, number>;
  matchable: boolean;
  ended_at_height: number | null;
}

/** A roster entry as the node exposes it: the key and the registered engine. */
export interface RosterMemberView {
  public_key: string;
  engine: string | null;
  variant: VariantName;
  max_games: number;
  funder?: string | null;
  subnet?: string | null;
  asn?: number | null;
}

/** A derived epoch beacon with the reveals it commits to. */
export interface Beacon {
  network: string;
  epoch: number;
  hash: string;
  block_hash: string;
  reveals: { miner: string; commitment: string; nonce: string }[];
  drand_used: boolean;
  drand_round: number | null;
  drand_signature: string | null;
}

/** One witness signature on a clock receipt. */
export interface ClockWitnessSignature {
  witness: string;
  signature: string;
}

/** A relay receipt for one accepted post-opening move. */
export interface MoveReceipt {
  kind: "move";
  match_id: string;
  ply: number;
  seat: string;
  san: string;
  received_at_ms: number;
  white_ms: number;
  black_ms: number;
  witnesses: ClockWitnessSignature[];
}

/** A relay receipt for a flag fall: the losing seat ran out of time. */
export interface FlagReceipt {
  kind: "flag";
  match_id: string;
  ply: number;
  seat: string;
  received_at_ms: number;
  white_ms: number;
  black_ms: number;
  witnesses: ClockWitnessSignature[];
}

/** One witness's hybrid signature over a stream root. */
export interface CheckpointSignature {
  witness: string;
  signature: string;
}

/**
 * A witness-quorum hybrid signature over a folded stream root
 * (`StreamCheckpoint` in Python).
 */
export interface StreamCheckpoint {
  network: string;
  kind: "moves" | "clock" | "receipt";
  match_id: string;
  ply: number;
  root: string;
  witnesses: CheckpointSignature[];
}

/** One ply inside a refused-checkmate bundle: no per-ply signature. */
export interface CommittedMove {
  ply: number;
  seat: string;
  san: string;
}

/** A refused-checkmate bundle: the plies plus the witness checkpoint. */
export interface MoveEvidence {
  moves: CommittedMove[];
  checkpoint: StreamCheckpoint;
}

/** The evidence a time-forfeit proof needs (`ClockEvidence`). */
export interface ClockEvidence {
  time_control: TimeControl;
  final: FlagReceipt;
  /** A suffix of the receipts, at most `CLOCK_EVIDENCE_PLIES` long. */
  receipts: MoveReceipt[];
  checkpoint: StreamCheckpoint;
}

/** `GET /v1/matches/{id}/receipts` on the relay: everything it saw of the clock. */
export interface ClockBundleView {
  match_id: string;
  time_control: TimeControl;
  turn: Color;
  white_ms: number;
  black_ms: number;
  last_ply: number;
  started: boolean;
  receipts: MoveReceipt[];
  flag: FlagReceipt | null;
  checkpoint: StreamCheckpoint | null;
}

/** One round pairing, as the relay derives it. */
export interface Matchup {
  network: string;
  match_id: string;
  epoch: number;
  round: number;
  white: string;
  black: string;
  variant: VariantName;
}

/** The relay's lifecycle states for a session. */
export type RelayMatchStatus = "pending" | "active" | "finished" | "abandoned";

/** The relay's live view of one session. */
export interface RelayMatchView {
  matchup: Matchup;
  status: RelayMatchStatus;
  san_moves: string[];
  certificate: MatchCertificate;
  result: GameResult | null;
  pgn: string | null;
  time_control: TimeControl;
  white_ms: number;
  black_ms: number;
  turn: Color;
  last_ply: number;
  flagged: Color | null;
  receipts: number;
}

/** The relay's co-signed transcript: what a proof is built from. */
export type TranscriptView = Transcript;

/** One period of a miner's derived rating history (`/v1/ratings/{address}`). */
export interface RatingPoint {
  epoch: number;
  height: number;
  rating: number;
  deviation: number;
  volatility: number;
  games: number;
  wins: number;
  draws: number;
  losses: number;
}

/** One row of the derived rating leaderboard (`/v1/ratings`). */
export interface MinerRating {
  address: string;
  rank: number;
  rating: number;
  deviation: number;
  volatility: number;
  games: number;
  wins: number;
  draws: number;
  losses: number;
  variant: VariantName;
  provisional: boolean;
  last_epoch: number;
  last_height: number;
}

/** One bar of the node's fixed-width rating histogram. */
export interface RatingBucket {
  label: string;
  low: number | null;
  high: number | null;
  count: number;
}

export interface RatingDistribution {
  buckets: RatingBucket[];
  rated: number;
  mean: number;
  median: number;
}

/**
 * `GET /v1/ratings`: Glicko-2 ratings replayed from settled proofs.
 *
 * The node derives these; there is no route that accepts a rating from a miner.
 */
export interface RatingsView {
  network: string;
  height: number;
  tip_hash: string;
  algorithm: "glicko-2";
  rating_period: "epoch";
  rated_epochs: number;
  games: number;
  miners: MinerRating[];
  distribution: RatingDistribution;
}

/** `GET /v1/ratings/{address}`: one miner's standing and its history. */
export interface MinerRatingDetail {
  network: string;
  address: string;
  rank: number | null;
  rating: number;
  deviation: number;
  volatility: number;
  games: number;
  wins: number;
  draws: number;
  losses: number;
  variant: VariantName;
  provisional: boolean;
  last_epoch: number | null;
  last_height: number | null;
  history: RatingPoint[];
}



