import { useCallback, useRef, useState } from "react";
import type { SearchResult } from "../types";
import { callTool } from "../mcp-client";

/** Mock symbol data for fallback when MCP is not available. */
const MOCK_SYMBOLS: SearchResult[] = [
  { node_id: "example/services/api/handler.py:handle_request:Function", name: "handle_request", kind: "Function", file_path: "example/services/api/handler.py", score: 1.0 },
  { node_id: "example/services/api/handler.py:validate_input:Function", name: "validate_input", kind: "Function", file_path: "example/services/api/handler.py", score: 0.9 },
  { node_id: "example/services/invoice/pipeline.py:process_invoice:Function", name: "process_invoice", kind: "Function", file_path: "example/services/invoice/pipeline.py", score: 0.85 },
  { node_id: "example/services/invoice/pipeline.py:encode_frame:Function", name: "encode_frame", kind: "Function", file_path: "example/services/invoice/pipeline.py", score: 0.8 },
  { node_id: "db/depot/session.py:SessionDAO:Class", name: "SessionDAO", kind: "Class", file_path: "db/depot/session.py", score: 0.75 },
  { node_id: "core/auth/token.py:verify_token:Function", name: "verify_token", kind: "Function", file_path: "core/auth/token.py", score: 0.7 },
  { node_id: "example/services/widget/engine.py:generate_widget:Function", name: "generate_widget", kind: "Function", file_path: "example/services/widget/engine.py", score: 0.65 },
  { node_id: "example/temporal/workflows/invoice.py:InvoiceWorkflow:Class", name: "InvoiceWorkflow", kind: "Class", file_path: "example/temporal/workflows/invoice.py", score: 0.6 },
  { node_id: "core/storage/s3.py:upload_to_s3:Function", name: "upload_to_s3", kind: "Function", file_path: "core/storage/s3.py", score: 0.55 },
  { node_id: "app/api/routes.py:APIRouter:Class", name: "APIRouter", kind: "Class", file_path: "app/api/routes.py", score: 0.5 },
  { node_id: "example/services/api/handler.py:send_response:Function", name: "send_response", kind: "Function", file_path: "example/services/api/handler.py", score: 0.45 },
  { node_id: "example/services/invoice/pipeline.py:merge_audio:Function", name: "merge_audio", kind: "Function", file_path: "example/services/invoice/pipeline.py", score: 0.4 },
];

const DEBOUNCE_MS = 200;

function parseSearchResults(raw: unknown): SearchResult[] {
  if (!raw || typeof raw !== "object") return [];

  const result = raw as Record<string, unknown>;
  if (Array.isArray(result.content)) {
    for (const item of result.content) {
      if (
        typeof item === "object" &&
        item !== null &&
        "text" in item &&
        typeof (item as Record<string, unknown>).text === "string"
      ) {
        try {
          const parsed = JSON.parse((item as Record<string, string>).text);
          if (Array.isArray(parsed)) {
            return parsed.map((row: Record<string, unknown>) => ({
              node_id: String(row.node_id ?? ""),
              name: String(row.name ?? ""),
              kind: String(row.kind ?? ""),
              file_path: String(row.file_path ?? ""),
              score: typeof row.score === "number" ? row.score : 0,
              snippet: typeof row.snippet === "string" ? row.snippet : undefined,
            }));
          }
        } catch {
          // Not valid JSON
        }
      }
    }
  }
  return [];
}

function mockSearch(query: string): SearchResult[] {
  const q = query.toLowerCase();
  return MOCK_SYMBOLS.filter(
    (s) =>
      s.name.toLowerCase().includes(q) ||
      s.file_path.toLowerCase().includes(q) ||
      s.kind.toLowerCase().includes(q),
  ).slice(0, 8);
}

interface UseSearch {
  results: SearchResult[];
  loading: boolean;
  search: (text: string) => void;
  deepSearch: (text: string) => void;
  clear: () => void;
}

export function useSearch(): UseSearch {
  const [results, setResults] = useState<SearchResult[]>([]);
  const [loading, setLoading] = useState(false);
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const search = useCallback((text: string) => {
    if (debounceRef.current) {
      clearTimeout(debounceRef.current);
    }

    if (!text.trim()) {
      setResults([]);
      setLoading(false);
      return;
    }

    setLoading(true);
    debounceRef.current = setTimeout(async () => {
      try {
        const raw = await callTool("query", { query: text, mode: "bm25" });
        const parsed = parseSearchResults(raw);
        if (parsed.length > 0) {
          setResults(parsed);
        } else {
          setResults(mockSearch(text));
        }
      } catch {
        // MCP not available -- use mock search
        setResults(mockSearch(text));
      } finally {
        setLoading(false);
      }
    }, DEBOUNCE_MS);
  }, []);

  const deepSearch = useCallback(async (text: string) => {
    if (!text.trim()) {
      setResults([]);
      return;
    }

    setLoading(true);
    try {
      const raw = await callTool("query", { query: text });
      const parsed = parseSearchResults(raw);
      if (parsed.length > 0) {
        setResults(parsed);
      } else {
        setResults(mockSearch(text));
      }
    } catch {
      setResults(mockSearch(text));
    } finally {
      setLoading(false);
    }
  }, []);

  const clear = useCallback(() => {
    setResults([]);
    setLoading(false);
    if (debounceRef.current) {
      clearTimeout(debounceRef.current);
    }
  }, []);

  return { results, loading, search, deepSearch, clear };
}
