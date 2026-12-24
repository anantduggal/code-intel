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

/** One of the page's questions to the graph, by name (code_intel/explorer/page.py). */
export function ask<T>(question: string, values: Record<string, unknown> = {}): Promise<T> {
  return callTool<T>("page", { question, ...values });
}
