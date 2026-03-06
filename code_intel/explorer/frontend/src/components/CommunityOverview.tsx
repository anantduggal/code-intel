import { useEffect, useState } from "react";
import type { CommunityData, ProcessRef } from "../types";
import { useCommunities } from "../hooks/useCommunities";
import { callTool } from "../mcp-client";

const COMMUNITY_COLORS = [
  "#e63946", "#f4a261", "#e9c46a", "#2a9d8f", "#58a6ff",
  "#bc6ff1", "#ff6b9d", "#06d6a0", "#ffd166", "#83c5be",
];

interface CommunityOverviewProps {
  onSelectCommunity: (communityId: string) => void;
  onShowAll: () => void;
  onSelectProcess?: (processId: string, processName: string) => void;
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
 * Fetch all processes grouped by community. Returns a map from communityId to ProcessRef[].
 * Uses a single Cypher query: find all STEP_IN_PROCESS edges and group by the community
 * of the step node.
 */
function useCommunityProcesses(): Map<string, ProcessRef[]> {
  const [processMap, setProcessMap] = useState<Map<string, ProcessRef[]>>(new Map());

  useEffect(() => {
    let cancelled = false;

    async function fetchProcesses() {
      try {
        const result = await callTool("cypher", {
          query: `MATCH (sym:CodeNode)-[r1:CodeRelation]->(proc:CodeNode), (sym)-[r2:CodeRelation]->(c:CodeNode) WHERE r1.type = 'STEP_IN_PROCESS' AND r2.type = 'MEMBER_OF' AND c.kind = 'Community' RETURN DISTINCT proc.id AS id, proc.name AS name, c.id AS communityId`,
        });

        if (cancelled) return;

        const rows = parseCypherRows(result);
        const map = new Map<string, ProcessRef[]>();
        for (const row of rows) {
          const communityId = typeof row.communityId === "string" ? row.communityId : "";
          const processRef: ProcessRef = {
            id: typeof row.id === "string" ? row.id : "",
            name: typeof row.name === "string" ? row.name : "",
          };
          if (!communityId || !processRef.id) continue;
          const existing = map.get(communityId) ?? [];
          // Deduplicate by process ID
          if (!existing.some((p) => p.id === processRef.id)) {
            existing.push(processRef);
            map.set(communityId, existing);
          }
        }

        if (!cancelled) setProcessMap(map);
      } catch {
        // MCP unavailable -- no process data
      }
    }

    fetchProcesses();
    return () => {
      cancelled = true;
    };
  }, []);

  return processMap;
}

export default function CommunityOverview({ onSelectCommunity, onShowAll, onSelectProcess }: CommunityOverviewProps) {
  const { communities, loading, error, retry } = useCommunities();
  const processMap = useCommunityProcesses();

  return (
    <div style={{ padding: "2rem", maxWidth: "1400px", margin: "0 auto" }}>
      <Header
        count={communities.length}
        loading={loading}
        onShowAll={onShowAll}
      />
      {error && <ErrorBanner message={error} onRetry={retry} />}
      {loading ? (
        <SkeletonGrid />
      ) : (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
            gap: "1rem",
          }}
        >
          {communities.map((c, i) => (
            <CommunityCard
              key={c.id}
              community={c}
              color={COMMUNITY_COLORS[i % COMMUNITY_COLORS.length]}
              onClick={() => onSelectCommunity(c.id)}
              processes={processMap.get(c.id) ?? []}
              onSelectProcess={onSelectProcess}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function Header({
  count,
  loading,
  onShowAll,
}: {
  count: number;
  loading: boolean;
  onShowAll: () => void;
}) {
  return (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        marginBottom: "1.5rem",
      }}
    >
      <div>
        <h1 style={{ fontSize: "1.75rem", fontWeight: 600 }}>Code Intelligence Explorer</h1>
        <p style={{ color: "var(--text-secondary)", fontSize: "0.9rem", marginTop: "0.25rem" }}>
          {loading ? "Loading communities..." : `${count} communities`}
        </p>
      </div>
      <button
        onClick={onShowAll}
        style={{
          background: "var(--bg-tertiary)",
          color: "var(--accent)",
          border: "1px solid var(--border)",
          borderRadius: "6px",
          padding: "0.5rem 1rem",
          cursor: "pointer",
          fontSize: "0.875rem",
          fontWeight: 500,
        }}
      >
        Show All
      </button>
    </div>
  );
}

function ErrorBanner({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <div
      style={{
        background: "#3d1f1f",
        border: "1px solid #6e3630",
        borderRadius: "6px",
        padding: "1rem",
        marginBottom: "1rem",
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
      }}
    >
      <span style={{ color: "#f87171" }}>{message}</span>
      <button
        onClick={onRetry}
        style={{
          background: "transparent",
          color: "var(--accent)",
          border: "1px solid var(--accent)",
          borderRadius: "4px",
          padding: "0.3rem 0.7rem",
          cursor: "pointer",
          fontSize: "0.8rem",
        }}
      >
        Retry
      </button>
    </div>
  );
}

function CommunityCard({
  community,
  color,
  onClick,
  processes,
  onSelectProcess,
}: {
  community: CommunityData;
  color: string;
  onClick: () => void;
  processes: ProcessRef[];
  onSelectProcess?: (processId: string, processName: string) => void;
}) {
  const { metadata } = community;
  const topSymbols = metadata.top_symbols.slice(0, 3).join(", ");
  const topDirs = metadata.directories.slice(0, 2).join(", ");
  const displayProcesses = processes.slice(0, 3);

  return (
    <div
      onClick={onClick}
      role="button"
      tabIndex={0}
      onKeyDown={(e) => {
        if (e.key === "Enter" || e.key === " ") onClick();
      }}
      style={{
        background: "var(--bg-secondary)",
        border: "1px solid var(--border)",
        borderRadius: "8px",
        padding: "1.25rem",
        cursor: "pointer",
        position: "relative",
        overflow: "hidden",
        transition: "background 0.15s ease",
      }}
      onMouseEnter={(e) => {
        (e.currentTarget as HTMLElement).style.background = "var(--bg-tertiary)";
      }}
      onMouseLeave={(e) => {
        (e.currentTarget as HTMLElement).style.background = "var(--bg-secondary)";
      }}
    >
      {/* Color accent bar */}
      <div
        style={{
          position: "absolute",
          left: 0,
          top: 0,
          bottom: 0,
          width: "4px",
          background: color,
          borderRadius: "8px 0 0 8px",
        }}
      />

      {/* Community name + badge */}
      <div
        style={{
          display: "flex",
          alignItems: "center",
          gap: "0.5rem",
          marginBottom: "0.75rem",
          paddingLeft: "0.5rem",
        }}
      >
        <span style={{ fontWeight: 600, fontSize: "1.1rem" }}>{community.name}</span>
        <span
          style={{
            background: color + "22",
            color: color,
            fontSize: "0.75rem",
            padding: "0.15rem 0.5rem",
            borderRadius: "10px",
            fontWeight: 500,
          }}
        >
          {metadata.member_count}
        </span>
      </div>

      {/* Intent */}
      {metadata.intent && (
        <p
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.85rem",
            marginBottom: "0.6rem",
            paddingLeft: "0.5rem",
            lineHeight: 1.4,
          }}
        >
          {metadata.intent}
        </p>
      )}

      {/* Top symbols */}
      {topSymbols && (
        <div style={{ paddingLeft: "0.5rem", marginBottom: "0.4rem" }}>
          <span
            style={{
              color: "var(--text-secondary)",
              fontSize: "0.75rem",
              textTransform: "uppercase",
              letterSpacing: "0.05em",
            }}
          >
            Top symbols
          </span>
          <p style={{ fontSize: "0.85rem", color: "var(--accent)", fontFamily: "monospace" }}>
            {topSymbols}
          </p>
        </div>
      )}

      {/* Directories */}
      {topDirs && (
        <div style={{ paddingLeft: "0.5rem", marginBottom: displayProcesses.length > 0 ? "0.4rem" : undefined }}>
          <span
            style={{
              color: "var(--text-secondary)",
              fontSize: "0.75rem",
              textTransform: "uppercase",
              letterSpacing: "0.05em",
            }}
          >
            Directories
          </span>
          <p
            style={{
              fontSize: "0.8rem",
              color: "var(--text-secondary)",
              fontFamily: "monospace",
            }}
          >
            {topDirs}
          </p>
        </div>
      )}

      {/* Processes */}
      {displayProcesses.length > 0 && (
        <div style={{ paddingLeft: "0.5rem" }}>
          <span
            style={{
              color: "var(--text-secondary)",
              fontSize: "0.75rem",
              textTransform: "uppercase",
              letterSpacing: "0.05em",
            }}
          >
            Processes
          </span>
          <div style={{ display: "flex", flexDirection: "column", gap: "0.2rem", marginTop: "0.15rem" }}>
            {displayProcesses.map((proc) => (
              <span
                key={proc.id}
                onClick={(e) => {
                  e.stopPropagation();
                  onSelectProcess?.(proc.id, proc.name);
                }}
                style={{
                  fontSize: "0.8rem",
                  color: "#ff6b9d",
                  cursor: "pointer",
                  fontFamily: "monospace",
                }}
                onMouseEnter={(e) => {
                  e.currentTarget.style.textDecoration = "underline";
                }}
                onMouseLeave={(e) => {
                  e.currentTarget.style.textDecoration = "none";
                }}
              >
                {proc.name}
              </span>
            ))}
            {processes.length > 3 && (
              <span style={{ fontSize: "0.7rem", color: "var(--text-secondary)" }}>
                +{processes.length - 3} more
              </span>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function SkeletonGrid() {
  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fill, minmax(300px, 1fr))",
        gap: "1rem",
      }}
    >
      {Array.from({ length: 6 }).map((_, i) => (
        <div
          key={i}
          style={{
            background: "var(--bg-secondary)",
            border: "1px solid var(--border)",
            borderRadius: "8px",
            padding: "1.25rem",
            height: "160px",
            animation: "pulse 1.5s ease-in-out infinite",
          }}
        />
      ))}
      <style>{`
        @keyframes pulse {
          0%, 100% { opacity: 1; }
          50% { opacity: 0.5; }
        }
      `}</style>
    </div>
  );
}
