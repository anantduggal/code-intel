// Where the lines of the drawing run. Rows are given by their heights; row k's line starts at its middle.
import type { Drawing, Row } from "./types";

export type ShownRow = Row & { more?: boolean };
export interface Fold {
  rows: ShownRow[];
  links: Drawing["links"];
  red: Drawing["red"];
}

/** So many users, and so many that are used, are shown of one definition before the rest is one row. */
const NEAR = 7;

/** The rows to draw: of one definition with many users the first few, and one row for the others, until it is opened. */
export function folded(d: Drawing, open: boolean): Fold {
  if (!d.one || open) return d;
  const at = d.rows.findIndex((r) => r.end); // above it whoever uses it and what leads to it, below it what it uses
  const keep: number[] = [];
  const rows: ShownRow[] = [];
  const part = (from: number, k: number, what: string) => {
    const shown = k > NEAR + 1 ? NEAR : k;
    const hits = d.rows.slice(from + shown, from + k).filter((r) => r.hits).length;
    const more = (): ShownRow => ({ label: `${(k - shown).toLocaleString("en-US")} more ${what}`, sub: "", open: {}, size: 0, code: [], hits, names: [], end: false, more: true });
    for (let i = from; i < from + shown; i++) rows.push({ ...d.rows[i] }), keep.push(i);
    if (k > shown) rows.push(more()), keep.push(-1);
  };
  part(0, at, "use it");
  rows.push(d.rows[at]);
  const middle = rows.length - 1;
  part(at + 1, d.rows.length - at - 1, "are used by it");
  const links = rows.map((_, k): [number, number, number] => (k < middle ? [k, middle, 1] : [middle, k, 1])).filter((_, k) => k !== middle);
  return { rows, links, red: links.filter(([a, b]) => b === middle && rows[a].hits > 0) };
}

/** The height of each row: as much of the window as there is, and room for the code that stands in it. */
export function heights(rows: Row[], level: Drawing["level"], room: number, code: number): number[] {
  if (level === "one") return rows.map((r) => Math.max(46, r.end ? r.code.length * code + 28 : 46));
  if (level === "function" && rows.length <= 4) return rows.map((r) => Math.max(120, r.code.length * 24 + 40, Math.min(290, room / rows.length)));
  return rows.map(() => Math.max(32, Math.min(42, Math.floor(room / rows.length))));
}

export function arcs(links: Drawing["links"], red: Drawing["red"], high: number[], wide: number) {
  const y: number[] = [];
  high.reduce((top, h, k) => ((y[k] = top + h / 2), top + h), 0);
  const back = links.some(([a, b]) => a > b);
  const axis = back ? Math.max(24, wide * 0.17) : 14;
  const width = wide;
  const right = width - axis - 8;
  const far = Math.max(1, ...links.filter(([a, b]) => a < b).map(([a, b]) => y[b] - y[a]));
  const top = Math.max(1, ...links.map(([, , k]) => k));
  const line = ([a, b, k]: [number, number, number], least: number) => {
    const tall = Math.abs(y[b] - y[a]);
    const down = b > a;
    const reach = down ? Math.min(right, Math.max(14, right * Math.sqrt(tall / far)), Math.max(14, tall * 0.62)) : Math.min(axis - 8, 8 + tall * 0.1);
    const x = axis + (down ? 4 : -4);
    return { d: `M${x} ${y[a]} A${reach.toFixed(1)} ${(tall / 2).toFixed(1)} 0 0 1 ${x} ${y[b]}`, w: top === 1 ? (links.length < 4 ? 3 : 2) : least + 5.5 * Math.sqrt(k / top) };
  };
  const isRed = new Set(red.map(([a, b]) => `${a} ${b}`));
  const order = (l: Drawing["links"]) => [...l].sort((p, q) => p[2] - q[2]);
  return { width, axis, y, grey: order(links.filter(([a, b]) => !isRed.has(`${a} ${b}`))).map((l) => line(l, 0.6)), reds: order(red).map((l) => line(l, 1.4)) };
}

/** So much of a single line of code has room; what is marked in it must be in sight. */
const SIGHT = 44;

/** A line of code and where *word* stands in it. A single line that is too long is cut in front of the word, not over it. */
export function shown(line: string, word: string | undefined, only: boolean): { text: string; at: number } {
  const at = word ? line.search(new RegExp(`(?<![\\w$])${word.replace(/\W/g, "\\$&")}(?![\\w$])`)) : -1;
  if (!only || at + (word?.length ?? 0) < SIGHT) return { text: line, at };
  const from = Math.max(0, at - 14);
  return { text: `\u2026${line.slice(from)}`, at: at - from + 1 };
}
