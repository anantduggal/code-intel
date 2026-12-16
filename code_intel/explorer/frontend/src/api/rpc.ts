// Transport only: the MCP `tools/call` envelope over POST /api/mcp. No app knowledge lives here.

const TIMEOUT_MS = 30_000;

export class RpcError extends Error {
  readonly code?: number;
  constructor(message: string, code?: number) {
    super(message);
    this.name = "RpcError";
    this.code = code;
  }
}

let nextId = 1;

export async function callTool<T>(name: string, args: Record<string, unknown>): Promise<T> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    const res = await fetch("/api/mcp", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ jsonrpc: "2.0", id: nextId++, method: "tools/call", params: { name, arguments: args } }),
      signal: controller.signal,
    });
    if (!res.ok) throw new RpcError(`HTTP ${res.status} from /api/mcp`, res.status);
    const json = await res.json();
    if (json.error) throw new RpcError(json.error.message ?? "RPC error", json.error.code);
    const text = json.result?.content?.[0]?.text;
    if (typeof text !== "string") return json.result as T;
    try {
      return JSON.parse(text) as T;
    } catch {
      throw new RpcError(text);
    }
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new RpcError(`${name} timed out after ${TIMEOUT_MS / 1000}s`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

/** Escape backslashes for a single-quoted Cypher literal (Kuzu reads backslash escapes). */
export function escapeCypher(value: string): string {
  return value.replace(/\\/g, "\\\\");
}

/**
 * A complete, quote-safe Cypher string literal. The bridge's validator rejects \' (it also reads the query
 * without backslash escapes) and Kuzu has no '' escape, so a single quote is spliced in as + "'" +.
 */
export function cypherString(value: string): string {
  return value
    .split("'")
    .map((part) => `'${escapeCypher(part)}'`)
    .join(` + "'" + `);
}

export async function cypher<T = Record<string, unknown>>(query: string): Promise<T[]> {
  const rows = await callTool<unknown>("cypher", { query });
  return Array.isArray(rows) ? (rows as T[]) : [];
}

/** The bridge caps every query at 1000 rows, so page with SKIP until a short page (or `max` rows). */
export const PAGE = 1000;
export async function cypherAll<T = Record<string, unknown>>(query: string, max = 5000): Promise<T[]> {
  const out: T[] = [];
  for (let skip = 0; skip < max; skip += PAGE) {
    const rows = await cypher<T>(`${query} SKIP ${skip} LIMIT ${Math.min(PAGE, max - skip)}`);
    out.push(...rows);
    if (rows.length < PAGE) break;
  }
  return out;
}

/** Ids per `IN [...]` list: a chunk's rows fit one page, so each chunk is one request. */
export const ID_CHUNK = 200;

/**
 * Rows for a list of ids: `query` is given a chunk's `IN` list (ID_CHUNK ids) and must order its rows; each chunk is
 * paged by cypherAll. Not plain cypher(): a query with no LIMIT gets the bridge's default of 100 rows, which cut the
 * changes overlay's community lookup short for any diff touching more than 100 symbols.
 */
export async function cypherForIds<T = Record<string, unknown>>(ids: string[], query: (list: string) => string, max = PAGE): Promise<T[]> {
  const chunks: string[][] = [];
  for (let i = 0; i < ids.length; i += ID_CHUNK) chunks.push(ids.slice(i, i + ID_CHUNK));
  const pages = await Promise.all(chunks.map((c) => cypherAll<T>(query(`[${c.map(cypherString).join(", ")}]`), max)));
  return pages.flat();
}
