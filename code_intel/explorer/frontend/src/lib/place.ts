// Where the page is, and its address: everything stands in the part after "#", so that a link opens what somebody looked at.
import type { Drawing, Question, Scope } from "./types";

export interface Place {
  scope: Scope;
  question: Question;
  /** The way from one definition to another; `to` is empty while it is being picked. */
  path: { from: string; to: string; all: boolean } | null;
  /** All that is marked, by name, in place of the drawing: the page of that list, 1 the first, or 0 for the drawing. */
  names: number;
}

export const HOME: Place = { scope: {}, question: {}, path: null, names: 0 };

const SCOPE = ["in", "skip", "group", "at", "by", "tests", "kind", "calls"] as const;

// "/" and ":" may stand as they are in this part of an address (RFC 3986, 3.5), so refs like origin/main...HEAD stay readable.
const enc = (s: string) => encodeURIComponent(s).replace(/%2F/gi, "/").replace(/%3A/gi, ":");

export function address(p: Place): string {
  const parts: string[] = [];
  for (const key of SCOPE) if (p.scope[key]) parts.push(p.scope[key] === "1" ? key : `${key}=${enc(p.scope[key]!)}`);
  if (p.question.break) parts.push(`break=${enc(p.question.break)}`);
  if (p.question.changes !== undefined) parts.push(`changes=${enc(p.question.changes)}`);
  if (p.question.dead !== undefined) parts.push("dead");
  if (p.path) {
    parts.push(`path=${enc(p.path.from)}`);
    if (p.path.to) parts.push(`to=${enc(p.path.to)}`);
    if (p.path.all) parts.push("edges=all");
  }
  if (p.names) parts.push(p.names === 1 ? "names" : `names=${p.names}`);
  return parts.length ? `#/?${parts.join("&")}` : "#/";
}

/** The place of an address, those of the first explorer too: `#/community/<id>?node=<id>`. */
export function placeOf(hash: string): Place {
  const [front, query = ""] = hash.replace(/^#/, "").split("?", 2);
  const given = new URLSearchParams(query);
  const scope: Record<string, string> = {};
  for (const key of SCOPE) if (given.has(key)) scope[key] = given.get(key) || "1";
  const community = front.match(/^\/community\/(.+)$/);
  if (community) scope.group = decodeURIComponent(community[1]);
  const node = given.get("node");
  if (node) scope.at = node;
  const question: Question = {};
  if (given.get("break")) question.break = given.get("break")!;
  if (given.has("changes")) question.changes = given.get("changes") ?? "";
  else if (given.has("dead")) question.dead = "";
  const from = given.get("path");
  const path = given.has("path") ? { from: from ?? "", to: given.get("to") ?? "", all: given.get("edges") === "all" } : null;
  return { scope: scope as Scope, question, path, names: given.has("names") ? Math.max(1, Math.trunc(Number(given.get("names"))) || 1) : 0 };
}

/** Another place, the question kept; not the filter by kind, since nothing says that it holds one of those. */
export const into = (p: Place, scope: Scope): Place => ({ ...HOME, scope: { ...(p.scope.calls && { calls: p.scope.calls }), ...scope }, question: p.question });

/** What a row of this place opens, or a part around it: the filter by kind stays, too. */
export const within = (p: Place, scope: Scope): Place => into(p, { ...(p.scope.kind && { kind: p.scope.kind }), ...scope });

/** The place that its page shows: without what the graph does not hold, and where nobody asked a question, what can break if the function
 *  changes that the page chose. */
export function answered(p: Place, d: Drawing): Place {
  const asked = p.question.dead !== undefined || p.question.changes !== undefined;
  const subject = d.mark?.kind === "break" && d.mark.subject?.id;
  return { ...p, scope: d.scope ?? p.scope, question: asked ? p.question : subject ? { break: subject } : {} };
}

/** The parts around this one, from the whole project on: what stands above the title. */
export function around(p: Place, project: string, group = ""): { name: string; place: Place }[] {
  const out = [{ name: project, place: within(p, {}) }];
  const { scope } = p;
  if (scope.by || scope.group) out.push({ name: "groups", place: within(p, { by: "group" }) });
  if (scope.group) out.push({ name: group, place: within(p, { group: scope.group }) });
  if (scope.tests) out.push({ name: "tests", place: within(p, { tests: "1", ...(scope.group && { group: scope.group }) }) });
  const where = scope.in ?? (scope.at ? scope.at.split(":")[0] : "");
  const steps = where.split("/");
  for (let i = 1; i <= steps.length; i++) {
    const name = steps[i - 1];
    if (!name) continue;
    const folder = steps.slice(0, i).join("/");
    out.push({ name: name === "*" ? "small folders" : name === "." ? "files in it" : name, place: within(p, { ...(scope.tests && { tests: scope.tests }), ...(scope.group && { group: scope.group }), in: i < steps.length ? `${folder}/` : folder }) });
  }
  return out;
}
