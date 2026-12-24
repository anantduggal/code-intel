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
  /** The files that this node stands for: it can be opened. */
  files?: string[];
  /** Drawn with its name whatever else is on screen. */
  named?: boolean;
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
  /** The galaxy's nodes that are no star (see OutsideGroups), and how many definitions they stand for. */
  outside?: { nodes: GraphNode[]; count: number };
  /** Set for a graph without any definition. */
  lookedAt?: LookedAt;
}

/** The server's `outside_groups` answer: what the graph holds outside the communities that are drawn as stars. */
export interface OutsideGroups {
  /** Definitions outside; every one is a node here, or counted in the file or folder that is. */
  count: number;
  nodes: { id: string; name: string; kind: string; file_path: string; start_line: number | null; count: number; files: string[] }[];
  edges: GraphEdge[];
  looked_at: LookedAt | null;
}

/** What the build of a graph without a definition had before it. */
export interface LookedAt {
  files: number;
  /** Files of code that the build read, and those that a setting kept from it. */
  read: number;
  skipped: number;
  /** File endings and how many files have each, most first. */
  endings: [string, number][];
  constants: number;
  /** Files and folders that git ignores, the graph's own left out. */
  ignored: string[];
  languages: string[];
  languages_off: string[];
  /** Files that the project's own settings leave out. */
  left_out: number;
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
  /** The places of its calls, in the file of the one who calls. */
  called_at?: Place[];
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

/** Where a call or use stands: its line, then its column (null or absent: not known) and, where the call there is only possible, how sure it is. */
export type Place = [line: number, column?: number | null, confidence?: number];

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
  /** The places of its calls, for one that uses the symbol directly. */
  called_at?: Place[];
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
  communityId: string | null;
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

/** Where one file uses a removed definition. */
export interface RemovedUse {
  file_path: string;
  lines: number[];
}

/** A definition the diff deletes and code still names. */
export interface RemovedSymbol {
  name: string;
  file_path: string;
  old_line: number;
  /** It breaks there. */
  referenced_by: RemovedUse[];
  /** Another definition of the name answers there now. */
  rebound: RemovedUse[];
  /** The code does not settle it. */
  unclear: RemovedUse[];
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
  removed: RemovedSymbol[];
  /** What of the diff the lists do not cover. */
  notes: string[];
}

/** A symbol the trace tool resolved (a source or target match, or a step of a path). */
export interface TraceSymbol {
  id: string;
  name: string;
  kind: string;
  file: string;
  line: number | null;
  end_line: number | null;
  is_test: boolean;
}

/** One step of a traced path: the symbol, and the edge into it from the step before (none on the first step). */
export interface TraceStep extends TraceSymbol {
  /** Edge type into this step: CALLS, IMPORTS, ..., or the tool's "constructs" (class -> constructor) / "override". */
  via: string | null;
  /** The places, in the previous step's file, of the calls into this step. */
  called_at: Place[];
  edge_confidence: number;
}

export interface TracePath {
  hops: number;
  /** Product of the edge confidences along the path. */
  confidence: number;
  steps: TraceStep[];
}

/** The bridge's `trace` answer: the trace tool's ranked paths, shortest first (code_intel/advanced/trace.py). */
export interface TraceResult {
  source: { query: string; matches: TraceSymbol[] };
  target: { query: string; matches: TraceSymbol[] };
  paths: TracePath[];
  max_hops: number;
  searched_hops: number;
  edge_types: string[];
  /** A search frontier was cut, so a path may be missing. */
  truncated: boolean;
  /** With no path, the shortest path the other way (target -> source), if any. */
  reverse: TracePath | null;
  elapsed_ms: number;
  error: string;
}
/**
 * The view-wide overlay open in the workspace. App keeps it, because a drill (or the way back out) mounts a new
 * workspace: the new one opens the same overlay for its own view.
 */
export type Overlay =
  | { kind: "dead" }
  | { kind: "changes"; ref: string }
  /** A path: picked (no target yet) or traced. Picking survives a search jump into another community. */
  | { kind: "path"; source: { id: string; name: string }; target: { id: string; name: string } | null; allEdges: boolean }
  | null;
