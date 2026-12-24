// The one way to the server: a named question over POST /api/mcp (code_intel/explorer/app.py).
import type { Drawing, Found, TraceResult } from "@/lib/types";
import type { Place } from "@/lib/place";

const TIMEOUT_MS = 30_000;
let nextId = 1;

async function ask<T>(name: string, args: Record<string, unknown>): Promise<T> {
  const res = await fetch("/api/mcp", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name, arguments: args } }),
    signal: AbortSignal.timeout(TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(`The server answered ${res.status}.`);
  const said = await res.json();
  if (said.error) throw new Error(said.error.message);
  return JSON.parse(said.result.content[0].text) as T;
}

export const drawing = (p: Place) => ask<Drawing>("drawing", { scope: p.scope, question: p.question, names: p.names });
export const find = (text: string) => ask<Found[]>("find", { text });
export const trace = (from: string, to: string, all: boolean) => ask<TraceResult>("trace", { source: from, target: to, all_edges: all });
