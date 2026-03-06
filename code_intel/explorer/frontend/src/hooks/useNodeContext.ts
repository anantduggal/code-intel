import { useEffect, useState } from "react";
import type { NodeContext, RelatedNode, ProcessRef, CouplingEntry } from "../types";
import { callTool } from "../mcp-client";

interface UseNodeContext {
  data: NodeContext | null;
  loading: boolean;
}

/**
 * Parse MCP cypher response into an array of row objects.
 * MCP returns { content: [{ type: "text", text: "<json>" }] }.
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

/** Safe string extraction from a row field. */
function str(val: unknown): string {
  return typeof val === "string" ? val : "";
}

/** Safe number extraction from a row field. */
function num(val: unknown): number {
  return typeof val === "number" ? val : 0;
}

/**
 * Fetch all 8 categories of detail data for a selected node via Cypher queries.
 * Fires all queries in parallel with Promise.allSettled for graceful degradation.
 * Returns null when nodeId is null or all queries fail (MCP unavailable).
 */
export function useNodeContext(nodeId: string | null): UseNodeContext {
  const [data, setData] = useState<NodeContext | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!nodeId) {
      setData(null);
      return;
    }

    let cancelled = false;
    setLoading(true);

    async function fetchContext() {
      // Escape single quotes in nodeId for safety in Cypher literals
      const safeId = nodeId!.replace(/'/g, "\\'");

      // Fire all 8 queries in parallel
      const [
        callersResult,
        calleesResult,
        processesResult,
        communityResult,
        typesResult,
        heritageParentsResult,
        heritageChildrenResult,
        deadCodeResult,
        couplingResult,
      ] = await Promise.allSettled([
        // 1. Callers
        callTool("cypher", {
          query: `MATCH (other:CodeNode)-[r:CodeRelation]->(target:CodeNode) WHERE target.id = '${safeId}' AND r.type = 'CALLS' RETURN other.id AS id, other.name AS name, other.kind AS kind, other.file_path AS file_path, r.confidence AS confidence ORDER BY r.confidence DESC LIMIT 20`,
        }),
        // 2. Callees
        callTool("cypher", {
          query: `MATCH (source:CodeNode)-[r:CodeRelation]->(other:CodeNode) WHERE source.id = '${safeId}' AND r.type = 'CALLS' RETURN other.id AS id, other.name AS name, other.kind AS kind, other.file_path AS file_path, r.confidence AS confidence ORDER BY r.confidence DESC LIMIT 20`,
        }),
        // 3. Processes
        callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE sym.id = '${safeId}' AND r.type = 'STEP_IN_PROCESS' RETURN proc.id AS id, proc.name AS name`,
        }),
        // 4. Community
        callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r:CodeRelation]->(comm:CodeNode) WHERE sym.id = '${safeId}' AND r.type = 'MEMBER_OF' RETURN comm.id AS id, comm.name AS name`,
        }),
        // 5. Types
        callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r:CodeRelation]->(typ:CodeNode) WHERE sym.id = '${safeId}' AND r.type = 'USES_TYPE' RETURN typ.id AS id, typ.name AS name, typ.kind AS kind, typ.file_path AS file_path`,
        }),
        // 6a. Heritage -- parents (extends/implements from this node)
        callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r:CodeRelation]->(parent:CodeNode) WHERE sym.id = '${safeId}' AND r.type IN ['EXTENDS', 'IMPLEMENTS'] RETURN parent.id AS id, parent.name AS name, parent.kind AS kind, parent.file_path AS file_path, r.type AS edgeType`,
        }),
        // 6b. Heritage -- children (nodes extending/implementing this one)
        callTool("cypher", {
          query: `MATCH (child:CodeNode)-[r:CodeRelation]->(sym:CodeNode) WHERE sym.id = '${safeId}' AND r.type IN ['EXTENDS', 'IMPLEMENTS'] RETURN child.id AS id, child.name AS name, child.kind AS kind, child.file_path AS file_path, r.type AS edgeType`,
        }),
        // 7. Dead code status
        callTool("cypher", {
          query: `MATCH (n:CodeNode) WHERE n.id = '${safeId}' RETURN n.metadata AS metadata`,
        }),
        // 8. Coupling
        callTool("cypher", {
          query: `MATCH (a:CodeNode)-[r:CodeRelation]-(b:CodeNode) WHERE a.id = '${safeId}' AND r.type = 'COUPLED_WITH' RETURN b.id AS fileId, b.name AS fileName, r.metadata AS metadata`,
        }),
      ]);

      if (cancelled) return;

      // Parse callers
      const callers: RelatedNode[] =
        callersResult.status === "fulfilled"
          ? parseCypherRows(callersResult.value).map((row) => ({
              id: str(row.id),
              name: str(row.name),
              kind: str(row.kind),
              file_path: str(row.file_path),
              confidence: num(row.confidence),
            }))
          : [];

      // Parse callees
      const callees: RelatedNode[] =
        calleesResult.status === "fulfilled"
          ? parseCypherRows(calleesResult.value).map((row) => ({
              id: str(row.id),
              name: str(row.name),
              kind: str(row.kind),
              file_path: str(row.file_path),
              confidence: num(row.confidence),
            }))
          : [];

      // Parse processes
      const processes: ProcessRef[] =
        processesResult.status === "fulfilled"
          ? parseCypherRows(processesResult.value).map((row) => ({
              id: str(row.id),
              name: str(row.name),
            }))
          : [];

      // Parse community
      let community: { id: string; name: string } | null = null;
      if (communityResult.status === "fulfilled") {
        const rows = parseCypherRows(communityResult.value);
        if (rows.length > 0) {
          community = { id: str(rows[0].id), name: str(rows[0].name) };
        }
      }

      // Parse types
      const types: RelatedNode[] =
        typesResult.status === "fulfilled"
          ? parseCypherRows(typesResult.value).map((row) => ({
              id: str(row.id),
              name: str(row.name),
              kind: str(row.kind),
              file_path: str(row.file_path),
            }))
          : [];

      // Parse heritage
      const extendsNodes: RelatedNode[] =
        heritageParentsResult.status === "fulfilled"
          ? parseCypherRows(heritageParentsResult.value)
              .filter((row) => str(row.edgeType) === "EXTENDS")
              .map((row) => ({
                id: str(row.id),
                name: str(row.name),
                kind: str(row.kind),
                file_path: str(row.file_path),
                edgeType: str(row.edgeType),
              }))
          : [];

      const implementsNodes: RelatedNode[] =
        heritageParentsResult.status === "fulfilled"
          ? parseCypherRows(heritageParentsResult.value)
              .filter((row) => str(row.edgeType) === "IMPLEMENTS")
              .map((row) => ({
                id: str(row.id),
                name: str(row.name),
                kind: str(row.kind),
                file_path: str(row.file_path),
                edgeType: str(row.edgeType),
              }))
          : [];

      // Also include children (nodes that extend/implement this one)
      if (heritageChildrenResult.status === "fulfilled") {
        for (const row of parseCypherRows(heritageChildrenResult.value)) {
          const node: RelatedNode = {
            id: str(row.id),
            name: str(row.name),
            kind: str(row.kind),
            file_path: str(row.file_path),
            edgeType: str(row.edgeType),
          };
          if (str(row.edgeType) === "EXTENDS") {
            extendsNodes.push(node);
          } else {
            implementsNodes.push(node);
          }
        }
      }

      // Parse dead code
      let deadCode = { isDead: false, reason: null as string | null };
      if (deadCodeResult.status === "fulfilled") {
        const rows = parseCypherRows(deadCodeResult.value);
        if (rows.length > 0) {
          try {
            const meta = JSON.parse(str(rows[0].metadata) || "{}");
            if (meta.is_dead === true) {
              deadCode = { isDead: true, reason: meta.dead_reason ?? null };
            }
          } catch {
            // Invalid metadata JSON -- keep defaults
          }
        }
      }

      // Parse coupling
      const coupling: CouplingEntry[] =
        couplingResult.status === "fulfilled"
          ? parseCypherRows(couplingResult.value).map((row) => {
              let score = 0;
              let coChangeCount = 0;
              try {
                const meta = JSON.parse(str(row.metadata) || "{}");
                score = typeof meta.coupling_score === "number" ? meta.coupling_score : 0;
                coChangeCount = typeof meta.co_change_count === "number" ? meta.co_change_count : 0;
              } catch {
                // Invalid metadata JSON
              }
              return {
                fileId: str(row.fileId),
                fileName: str(row.fileName),
                score,
                coChangeCount,
              };
            })
          : [];

      // Check if ALL queries failed (MCP unavailable)
      const allFailed = [
        callersResult,
        calleesResult,
        processesResult,
        communityResult,
        typesResult,
        heritageParentsResult,
        heritageChildrenResult,
        deadCodeResult,
        couplingResult,
      ].every((r) => r.status === "rejected");

      if (!cancelled) {
        if (allFailed) {
          setData(null);
        } else {
          setData({
            callers,
            callees,
            processes,
            community,
            types,
            heritage: { extends: extendsNodes, implements: implementsNodes },
            deadCode,
            coupling,
          });
        }
        setLoading(false);
      }
    }

    fetchContext();
    return () => {
      cancelled = true;
    };
  }, [nodeId]);

  return { data, loading };
}
