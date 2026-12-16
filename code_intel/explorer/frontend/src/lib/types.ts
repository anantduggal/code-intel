export interface GraphNode {
  id: string;
  x: number;
  y: number;
  z: number;
  /** Node kind (Function, Class, Community, ...). */
  label: string;
  name: string;
  file_path?: string;
  start_line?: number;
  size: number;
  color: string;
  degree?: number;
  isCommunity?: boolean;
  memberCount?: number;
  /** Region a community star belongs to (repo, or top directory in a one-repo graph). */
  region?: string;
}

export interface GraphEdge {
  source: string;
  target: string;
  type: string;
  weight?: number;
}

export interface GraphData {
  nodes: GraphNode[];
  edges: GraphEdge[];
  total_nodes: number;
}

export interface CommunitySummary {
  id: string;
  name: string;
  memberCount: number;
  region: string;
  topSymbols: string[];
  directories: string[];
}

export type View = { kind: "galaxy" } | { kind: "community"; communityId: string; communityName?: string };

export interface NodeConnection {
  direction: "in" | "out";
  type: string;
  id: string;
  name: string;
  kind: string;
  file_path: string;
}

export interface NodeInfo {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number | null;
  end_line: number | null;
  docstring: string | null;
  repo: string | null;
  metadata: Record<string, unknown>;
  communityId: string | null;
  communityName: string | null;
}

export interface GraphTotals {
  nodes: number;
  edges: number;
  communities: number;
}

export interface SearchHit {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number | null;
  communityId: string | null;
  communityName: string | null;
}

/** Ask the open view to select a node (bumping nonce re-asks for the same id). */
export interface FocusRequest {
  id: string;
  nonce: number;
}

export type ImpactTier = "WILL BREAK" | "LIKELY AFFECTED" | "MAY NEED TESTING";

export interface ImpactSymbol {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number | null;
  depth: number;
  path_confidence: number;
  via: string;
  is_test: boolean;
  tier: ImpactTier;
}

export interface ImpactResult {
  symbol_id: string;
  max_depth: number;
  counts: Record<ImpactTier, number>;
  total: number;
  truncated: boolean;
  affected: ImpactSymbol[];
  callees: { id: string; name: string; kind: string; file_path: string; start_line: number | null }[];
}

export type DeadStatus = "dead" | "suspected" | "deprecated";

export interface DeadSymbol {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number | null;
  status: DeadStatus;
  reason: string;
}

export interface CommunityDeadCount {
  id: string;
  dead: number;
  possibly: number;
}

export interface ChangedSymbol {
  id: string;
  name: string;
  kind: string;
  file_path: string;
  start_line: number | null;
}

/** One symbol in a diff's blast radius; `changed` marks a changed symbol that another change reaches. */
export interface ChangesSymbol extends ImpactSymbol {
  changed: boolean;
  roots: string[];
  root_count: number;
}

/** The bridge's `changes` answer: the diff_impact tool's merged tiers, as lists. */
export interface ChangesResult {
  status: "ok";
  ref: string | null;
  max_depth: number;
  files: string[];
  other_files: number;
  changed: ChangedSymbol[];
  changed_total: number;
  analysed: number;
  counts: Record<ImpactTier, number>;
  total: number;
  truncated: boolean;
  affected: ChangesSymbol[];
}

/**
 * The view-wide overlay open in the workspace. App keeps it, because a drill (or the way back out) mounts a new
 * workspace: the new one opens the same overlay for its own view.
 */
export type Overlay = { kind: "dead" } | { kind: "changes"; ref: string } | null;
