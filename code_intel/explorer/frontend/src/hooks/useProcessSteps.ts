import { useEffect, useState } from "react";
import { callTool } from "../mcp-client";

export interface ProcessStep {
  nodeId: string;
  name: string;
  kind: string;
  filePath: string;
  order: number;
}

interface UseProcessSteps {
  steps: ProcessStep[];
  loading: boolean;
}

/**
 * Parse MCP cypher response into an array of row objects.
 * Reuses the same pattern as useNodeContext parseCypherRows.
 */
function parseCypherRows(raw: unknown): Record<string, unknown>[] {
  if (!raw || typeof raw !== "object") return [];
  const result = raw as Record<string, unknown>;
  if (Array.isArray(result.content)) {
    for (const item of result.content) {
      if (
        typeof item === "object" &&
        item !== null &&
        "text" in item &&
        typeof (item as Record<string, string>).text === "string"
      ) {
        try {
          const parsed = JSON.parse((item as Record<string, string>).text);
          if (Array.isArray(parsed)) {
            return parsed as Record<string, unknown>[];
          }
        } catch {
          // Not valid JSON -- skip
        }
      }
    }
  }
  return [];
}

/**
 * Fetch process chain steps via Cypher STEP_IN_PROCESS query.
 * Returns steps sorted by step_order ascending, extracted from edge metadata.
 * Gracefully degrades to empty array if MCP is unavailable.
 */
export function useProcessSteps(processId: string | null): UseProcessSteps {
  const [steps, setSteps] = useState<ProcessStep[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!processId) {
      setSteps([]);
      return;
    }

    let cancelled = false;
    setLoading(true);

    async function fetchSteps() {
      const safeId = processId!.replace(/'/g, "\\'");

      try {
        const result = await callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE proc.id = '${safeId}' AND r.type = 'STEP_IN_PROCESS' RETURN sym.id AS nodeId, sym.name AS name, sym.kind AS kind, sym.file_path AS filePath, r.metadata AS metadata`,
        });

        if (cancelled) return;

        const rows = parseCypherRows(result);
        const parsed: ProcessStep[] = rows.map((row) => {
          let order = 999;
          try {
            const meta =
              typeof row.metadata === "string"
                ? JSON.parse(row.metadata)
                : row.metadata;
            if (meta && typeof meta.step_order === "number") {
              order = meta.step_order;
            }
          } catch {
            // Invalid metadata -- use default order
          }

          return {
            nodeId: typeof row.nodeId === "string" ? row.nodeId : "",
            name: typeof row.name === "string" ? row.name : "",
            kind: typeof row.kind === "string" ? row.kind : "",
            filePath: typeof row.filePath === "string" ? row.filePath : "",
            order,
          };
        });

        // Sort by step_order ascending
        parsed.sort((a, b) => a.order - b.order);

        if (!cancelled) {
          setSteps(parsed);
          setLoading(false);
        }
      } catch {
        if (!cancelled) {
          setSteps([]);
          setLoading(false);
        }
      }
    }

    fetchSteps();
    return () => {
      cancelled = true;
    };
  }, [processId]);

  return { steps, loading };
}
