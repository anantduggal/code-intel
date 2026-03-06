import { useEffect, useState } from "react";
import { callTool } from "../mcp-client";

interface UseDeadNodes {
  deadNodeIds: Set<string>;
  loading: boolean;
}

/**
 * Fetch IDs of dead code nodes from the backend via Cypher query.
 * Returns an empty set on error (graceful degradation when MCP is unavailable).
 * Fetches once on mount.
 */
export function useDeadNodes(): UseDeadNodes {
  const [deadNodeIds, setDeadNodeIds] = useState<Set<string>>(new Set());
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;

    async function fetchDeadNodes() {
      try {
        const query = `MATCH (n:CodeNode) WHERE n.metadata IS NOT NULL AND n.metadata CONTAINS '"is_dead": true' RETURN n.id`;
        const result = await callTool("cypher", { query });

        if (cancelled) return;

        // Parse MCP response: content[].text -> JSON.parse -> array of rows
        const ids = new Set<string>();
        if (result && typeof result === "object") {
          const content = (result as Record<string, unknown>).content;
          if (Array.isArray(content)) {
            for (const item of content) {
              if (
                typeof item === "object" &&
                item !== null &&
                "text" in item &&
                typeof (item as Record<string, string>).text === "string"
              ) {
                try {
                  const parsed = JSON.parse(
                    (item as Record<string, string>).text,
                  );
                  if (Array.isArray(parsed)) {
                    for (const row of parsed) {
                      const id = (row as Record<string, unknown>).id ??
                        (row as Record<string, unknown>)["n.id"];
                      if (typeof id === "string") {
                        ids.add(id);
                      }
                    }
                  }
                } catch {
                  // Not valid JSON -- skip
                }
              }
            }
          }
        }

        if (!cancelled) {
          setDeadNodeIds(ids);
        }
      } catch {
        // MCP unavailable -- graceful degradation with empty set
        if (!cancelled) {
          setDeadNodeIds(new Set());
        }
      } finally {
        if (!cancelled) {
          setLoading(false);
        }
      }
    }

    fetchDeadNodes();
    return () => {
      cancelled = true;
    };
  }, []);

  return { deadNodeIds, loading };
}
