/** A part of the project: what a row opens (code_intel/explorer/drawing.py). */
export interface Scope {
  /** A folder ("a/b/"), its own files ("a/b/."), its small folders ("a/b/*") or a file. */
  in?: string;
  /** So many rows of a very full part stand before these. */
  skip?: string;
  group?: string;
  /** One definition, by id. */
  at?: string;
  by?: "group";
  tests?: "1";
  kind?: "function" | "class" | "type";
  /** Calls only, no other links. */
  calls?: "1";
}

/** What the red marks. */
export type Question = { break?: string; dead?: ""; changes?: string };

export interface Name {
  id: string;
  name: string;
  why: string;
}

/** Something from outside the project: a package that a file imports, or a name that a definition uses. */
export interface Outside {
  id: string;
  name: string;
}

export interface NamedAt extends Name {
  /** A method without its class, a file without its folders. */
  short: string;
  kind: string;
  /** For dead code its grade: 0 nothing uses it, 1 only dead code does, 2 perhaps unused. */
  rank: number;
  file: string;
  line: number;
  /** False where it only may be so. */
  sure: boolean;
  /** A test that is not in this drawing. */
  test: boolean;
  open: Scope;
}

export interface Row {
  label: string;
  sub: string;
  open: Scope;
  /** Definitions in it; for a function its lines. */
  size: number;
  /** It stands for several definitions. */
  many?: boolean;
  /** It stands for what has no row of its own. */
  rest?: boolean;
  code: string[];
  hits: number;
  names: Name[];
  /** The red lines lead here. */
  end: boolean;
  /** How the one in the middle uses it (the drawing of one definition). */
  via?: string;
}

export interface RemovedUse {
  file_path: string;
  lines: number[];
}

/** A definition that the diff deletes and code still names. */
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

export interface Mark {
  kind: "break" | "dead" | "changes";
  subject?: { id: string; name: string; short: string; file: string; line: number };
  /** Marked in this part, tests left out. */
  count: number;
  /** Of them one step away; for dead code: used by dead code only. */
  direct: number;
  /** For dead code: nothing uses them. */
  certain: number;
  /** Only perhaps so, and in none of the other numbers but the tests: the way to them is not sure; for dead code: perhaps unused. */
  perhaps: number;
  /** Marked, no test, and not in this drawing. */
  elsewhere: number;
  /** The same of those that are only perhaps so. */
  perhaps_elsewhere: number;
  in_tests: number;
  test_files: number;
  /** Test files that only perhaps reach it. */
  test_files_perhaps: number;
  /** One page of all that is marked, from number `start` on, of `listed`. */
  names: NamedAt[];
  start: number;
  listed: number;
  /** What leads to the subject from outside, or what it is itself: "route", "workflow", ... */
  entry?: string;
  /** How many of these lead to it. */
  entries?: number;
  /** What the `impact` tool says of one without a user. */
  note?: string;
  error?: string;
  files?: string[];
  other_files?: number;
  changed_total?: number;
  /** The names that the diff removes and that code still names. */
  removed?: RemovedSymbol[];
  /** What of the diff this does not cover. */
  notes?: string[];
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

export interface Drawing {
  project: string;
  commit: string;
  built: string;
  level: "function" | "file" | "folder" | "group" | "one";
  /** The folder that all of it is in. */
  top: string;
  files?: number;
  /** Constants only of a single file that has nothing else. */
  kinds?: { function?: number; class?: number; type?: number; constant?: number };
  rows: Row[];
  /** How many rows there are, also those that stand together in "N more". */
  parts?: number;
  /** What is drawn: what was asked for without what is `gone` or `none`. */
  scope?: Scope;
  /** What was asked for and is not in this graph. */
  gone?: string;
  /** The kind that was asked for and of which there is nothing here. */
  none?: string;
  /** The name of the group that is shown. */
  group?: string;
  /** From row, to row, how many. */
  links: [number, number, number][];
  red: [number, number, number][];
  /** The file that the most parts use, or, where functions stand among files, the function that the most use. */
  base?: { name: string; by: number } | null;
  groups?: number;
  tests?: { count: number; files: number };
  one?: {
    id: string;
    name: string;
    kind: string;
    file: string;
    line: number;
    end: number;
    doc: string;
    /** Its grade as dead code, if it has one (see NamedAt.rank). */
    dead: number | null;
    reason: string;
    users: number;
    /** Of them so many only perhaps. */
    perhaps: number;
    /** Tests that use it; they are not among the users, unless it is a test itself. */
    tests: number;
    /** What is defined in it: the methods of a class. */
    holds: Outside[];
    uses: number;
    group: { id: string; name: string } | null;
  };
  /** What a file imports, or what a definition uses, from outside the project. */
  outside?: Outside[];
  /** What the file of a definition imports from outside the project. */
  file_outside?: Outside[];
  /** Files that often change in one commit with this one. */
  together?: string[];
  /** The processes that this one is a step of. */
  steps?: string[];
  mark: Mark | null;
  looked_at: LookedAt | null;
}

export interface Found {
  name: string;
  kind: string;
  where: string;
  at?: string;
  in?: string;
}

/** A step of a path (code_intel/advanced/trace.py). */
export interface TraceStep {
  id: string;
  name: string;
  kind: string;
  file: string;
  line: number | null;
  is_test: boolean;
  /** The link into this step: CALLS, IMPORTS, ..., or the tool's "constructs" (class to constructor) or "override". */
  via: string | null;
  edge_confidence: number;
  /** False where the step only may be. */
  sure: boolean;
  /** What the step before does with this one: "calls it in lines 5, 8", "may call it"; empty for the first. */
  how: string;
}

export interface TracePath {
  hops: number;
  confidence: number;
  sure: boolean;
  steps: TraceStep[];
}

export interface TraceResult {
  source: { query: string; matches: unknown[] };
  target: { query: string; matches: unknown[] };
  /** Shortest first. */
  paths: TracePath[];
  max_hops: number;
  searched_hops: number;
  edge_types: string[];
  /** The search was cut, so a path may be missing. */
  truncated: boolean;
  /** With no path, the shortest one the other way. */
  reverse: TracePath | null;
  elapsed_ms: number;
  error: string;
}
