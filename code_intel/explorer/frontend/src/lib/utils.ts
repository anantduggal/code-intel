import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";
import type { Place } from "./types";

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** Last path segment, for compact display of file paths. */
export function basename(path: string | undefined | null): string {
  if (!path) return "";
  const i = path.lastIndexOf("/");
  return i === -1 ? path : path.slice(i + 1);
}

/** A place that is less sure than this is marked, as in every text answer. */
const CONFIDENT = 0.8;

/**
 * The lines of *places*: "5, 8 (2 times), 11 (uncertain)"; of many the first ten, and how many places there are. The page's twin
 * of format_places (code_intel/mcp/formatting.py): places.examples.json holds both to the same words.
 */
export function formatPlaces(places: Place[], most = 10): string {
  const lines = new Map<string, { line: number; unsure: boolean; times: number }>();
  for (const [line, , confidence] of places) {
    const unsure = confidence !== undefined && confidence < CONFIDENT;
    const seen = lines.get(`${line} ${unsure}`);
    if (seen) seen.times += 1;
    else lines.set(`${line} ${unsure}`, { line, unsure, times: 1 });
  }
  const shown = [...lines.values()].map((at) => `${at.line}${at.times > 1 ? ` (${at.times} times)` : ""}${at.unsure ? " (uncertain)" : ""}`);
  return shown.slice(0, most).join(", ") + (shown.length > most ? `, ... (${places.length} places)` : "");
}

/** "line 5", or "lines 5, 8, 9"; nothing where no place is known. */
export function linesOf(places: Place[] = []): string {
  const lines = new Set(places.map(([line]) => line)).size;
  return lines ? `${lines === 1 ? "line" : "lines"} ${formatPlaces(places)}` : "";
}

export function formatCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 10_000) return `${Math.round(n / 1000)}k`;
  if (n >= 1_000) return `${(n / 1000).toFixed(1)}k`;
  return String(n);
}
