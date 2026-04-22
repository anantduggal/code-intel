import { useEffect, useState } from "react";
import type { CommunityData, CommunityMetadata } from "../types";
import { callTool } from "../mcp-client";

const MOCK_COMMUNITIES: CommunityData[] = [
  {
    id: "community:0:Community",
    name: "API Handlers",
    metadata: {
      top_symbols: ["handle_request", "validate_input", "send_response"],
      directories: ["example/services/api/", "app/api/"],
      decorator_patterns: ["@router.post", "@router.get"],
      member_count: 47,
      intent: "HTTP request handling and validation",
      directory_concentration: 0.72,
    },
  },
  {
    id: "community:1:Community",
    name: "Invoice Pipeline",
    metadata: {
      top_symbols: ["process_invoice", "encode_frame", "merge_audio"],
      directories: ["example/services/invoice/", "lib/media_pipeline/"],
      decorator_patterns: ["@activity.defn", "@workflow.defn"],
      member_count: 63,
      intent: "Invoice processing and encoding pipeline",
      directory_concentration: 0.58,
    },
  },
  {
    id: "community:2:Community",
    name: "Database Layer",
    metadata: {
      top_symbols: ["SessionDAO", "query_builder", "migrate_schema"],
      directories: ["db/depot/", "core/db/"],
      decorator_patterns: ["@session_scope"],
      member_count: 91,
      intent: "Database access objects and session management",
      directory_concentration: 0.85,
    },
  },
  {
    id: "community:3:Community",
    name: "Authentication",
    metadata: {
      top_symbols: ["verify_token", "create_session", "check_permissions"],
      directories: ["example/services/auth/", "core/auth/"],
      decorator_patterns: ["@require_auth", "@login_required"],
      member_count: 32,
      intent: "User authentication and authorization",
      directory_concentration: 0.78,
    },
  },
  {
    id: "community:4:Community",
    name: "Widget Engine",
    metadata: {
      top_symbols: ["generate_widget", "render_face", "apply_expression"],
      directories: ["example/services/widget/", "lib/image_rendering/"],
      decorator_patterns: ["@workflow.defn"],
      member_count: 55,
      intent: "Widget generation and facial rendering",
      directory_concentration: 0.64,
    },
  },
  {
    id: "community:5:Community",
    name: "Temporal Workflows",
    metadata: {
      top_symbols: ["InvoiceWorkflow", "TranslationActivity", "retry_policy"],
      directories: ["example/temporal/workflows/", "example/temporal/activities/"],
      decorator_patterns: ["@workflow.defn", "@activity.defn", "@workflow.run"],
      member_count: 78,
      intent: "Distributed workflow orchestration with Temporal",
      directory_concentration: 0.91,
    },
  },
  {
    id: "community:6:Community",
    name: "Storage & Cache",
    metadata: {
      top_symbols: ["upload_to_s3", "get_cached", "invalidate_cache"],
      directories: ["core/storage/", "core/cache/"],
      decorator_patterns: ["@cached", "@retry"],
      member_count: 28,
      intent: "S3 storage operations and Redis caching layer",
      directory_concentration: 0.82,
    },
  },
];

interface UseCommunities {
  communities: CommunityData[];
  loading: boolean;
  error: string | null;
  retry: () => void;
}

function parseCommunities(raw: unknown): CommunityData[] {
  // The MCP cypher tool returns content as text with row data.
  // Attempt to extract community data from the response structure.
  if (!raw || typeof raw !== "object") return [];

  const result = raw as Record<string, unknown>;
  // MCP tool results typically have a content array with text items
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
              id: String(row.id ?? row["c.id"] ?? ""),
              name: String(row.name ?? row["c.name"] ?? ""),
              metadata: parseMetadata(row.metadata ?? row["c.metadata"]),
            }));
          }
        } catch {
          // Not valid JSON, continue trying
        }
      }
    }
  }
  return [];
}

function parseMetadata(raw: unknown): CommunityMetadata {
  const defaults: CommunityMetadata = {
    top_symbols: [],
    directories: [],
    decorator_patterns: [],
    member_count: 0,
    intent: "",
    directory_concentration: 0,
  };
  if (!raw) return defaults;

  const obj =
    typeof raw === "string" ? JSON.parse(raw) : (raw as Record<string, unknown>);
  return {
    top_symbols: Array.isArray(obj.top_symbols) ? obj.top_symbols : defaults.top_symbols,
    directories: Array.isArray(obj.directories) ? obj.directories : defaults.directories,
    decorator_patterns: Array.isArray(obj.decorator_patterns)
      ? obj.decorator_patterns
      : defaults.decorator_patterns,
    member_count: typeof obj.member_count === "number" ? obj.member_count : defaults.member_count,
    intent: typeof obj.intent === "string" ? obj.intent : defaults.intent,
    directory_concentration:
      typeof obj.directory_concentration === "number"
        ? obj.directory_concentration
        : defaults.directory_concentration,
  };
}

export function useCommunities(): UseCommunities {
  const [communities, setCommunities] = useState<CommunityData[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [retryCount, setRetryCount] = useState(0);

  useEffect(() => {
    let cancelled = false;

    async function fetchCommunities() {
      setLoading(true);
      setError(null);

      try {
        const result = await callTool("cypher", {
          query:
            "MATCH (c:CodeNode) WHERE c.kind = 'Community' RETURN c.id, c.name, c.metadata ORDER BY c.name",
        });
        if (cancelled) return;

        const parsed = parseCommunities(result);
        if (parsed.length > 0) {
          setCommunities(parsed);
        } else {
          // MCP returned empty -- fall back to mock
          setCommunities(MOCK_COMMUNITIES);
        }
      } catch {
        if (cancelled) return;
        // MCP not available -- use mock data
        setCommunities(MOCK_COMMUNITIES);
      } finally {
        if (!cancelled) setLoading(false);
      }
    }

    fetchCommunities();
    return () => {
      cancelled = true;
    };
  }, [retryCount]);

  return {
    communities,
    loading,
    error,
    retry: () => setRetryCount((c) => c + 1),
  };
}
