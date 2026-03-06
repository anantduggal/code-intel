import { useState, useEffect, useCallback } from "react";
import type { RelatedNode, ProcessRef, CouplingEntry } from "../types";
import { useNodeContext } from "../hooks/useNodeContext";
import { getBadge } from "../utils/colors";

const SECTION_COUNT = 8;

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

interface DetailPanelProps {
  nodeId: string;
  nodeName: string;
  nodeKind: string;
  nodeFilePath: string;
  onClose: () => void;
  onNavigateToNode: (nodeId: string) => void;
  onNavigateToProcess: (processId: string, processName: string) => void;
  onRegisterCycleSection?: (fn: () => void) => void;
}

// ---------------------------------------------------------------------------
// AccordionSection helper
// ---------------------------------------------------------------------------

function AccordionSection({
  title,
  count,
  children,
  defaultOpen = false,
  forceOpen,
}: {
  title: string;
  count: number;
  children: React.ReactNode;
  defaultOpen?: boolean;
  forceOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);

  useEffect(() => {
    if (forceOpen) setOpen(true);
  }, [forceOpen]);

  return (
    <div style={{ borderBottom: "1px solid var(--border)" }}>
      <button
        onClick={() => setOpen(!open)}
        style={{
          width: "100%",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          padding: "0.6rem 0.75rem",
          background: "transparent",
          border: "none",
          color: "var(--text-primary)",
          cursor: "pointer",
          fontSize: "0.85rem",
          fontWeight: 500,
          textAlign: "left",
        }}
      >
        <span style={{ display: "flex", alignItems: "center", gap: "0.5rem" }}>
          <span style={{ fontSize: "0.75rem", color: "var(--text-secondary)" }}>
            {open ? "\u25BC" : "\u25B6"}
          </span>
          {title}
        </span>
        <span
          style={{
            background: count > 0 ? "var(--accent)" + "33" : "var(--bg-tertiary)",
            color: count > 0 ? "var(--accent)" : "var(--text-secondary)",
            fontSize: "0.7rem",
            fontWeight: 600,
            padding: "0.1rem 0.45rem",
            borderRadius: "8px",
          }}
        >
          {count}
        </span>
      </button>
      {open && (
        <div style={{ padding: "0 0.75rem 0.5rem" }}>
          {children}
        </div>
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------
// List item renderers
// ---------------------------------------------------------------------------

function RelatedNodeItem({
  node,
  onClick,
  showConfidence = false,
}: {
  node: RelatedNode;
  onClick: () => void;
  showConfidence?: boolean;
}) {
  const badge = getBadge(node.kind);

  return (
    <div
      onClick={onClick}
      style={{
        display: "flex",
        alignItems: "center",
        gap: "0.5rem",
        padding: "0.35rem 0.25rem",
        cursor: "pointer",
        borderRadius: "4px",
        transition: "background 0.1s",
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.background = "var(--bg-tertiary)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = "transparent";
      }}
    >
      <span
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: "20px",
          height: "20px",
          borderRadius: "3px",
          background: badge.color + "22",
          color: badge.color,
          fontSize: "0.6rem",
          fontWeight: 600,
          flexShrink: 0,
        }}
      >
        {badge.label}
      </span>
      <div style={{ minWidth: 0, flex: 1 }}>
        <div style={{ fontSize: "0.8rem", fontWeight: 500, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {node.name}
        </div>
        <div
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.65rem",
            fontFamily: "monospace",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {node.file_path}
        </div>
      </div>
      {showConfidence && node.confidence !== undefined && (
        <span style={{ color: "var(--text-secondary)", fontSize: "0.65rem", flexShrink: 0 }}>
          {(node.confidence * 100).toFixed(0)}%
        </span>
      )}
    </div>
  );
}

function ProcessItem({
  process,
  onClick,
}: {
  process: ProcessRef;
  onClick: () => void;
}) {
  return (
    <div
      onClick={onClick}
      style={{
        display: "flex",
        alignItems: "center",
        gap: "0.5rem",
        padding: "0.35rem 0.25rem",
        cursor: "pointer",
        borderRadius: "4px",
        transition: "background 0.1s",
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.background = "var(--bg-tertiary)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = "transparent";
      }}
    >
      <span
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: "20px",
          height: "20px",
          borderRadius: "3px",
          background: "#ff6b9d22",
          color: "#ff6b9d",
          fontSize: "0.6rem",
          fontWeight: 600,
          flexShrink: 0,
        }}
      >
        P
      </span>
      <span style={{ fontSize: "0.8rem", fontWeight: 500 }}>{process.name}</span>
    </div>
  );
}

function CouplingItem({
  entry,
  onClick,
}: {
  entry: CouplingEntry;
  onClick: () => void;
}) {
  return (
    <div
      onClick={onClick}
      style={{
        display: "flex",
        alignItems: "center",
        gap: "0.5rem",
        padding: "0.35rem 0.25rem",
        cursor: "pointer",
        borderRadius: "4px",
        transition: "background 0.1s",
      }}
      onMouseEnter={(e) => {
        e.currentTarget.style.background = "var(--bg-tertiary)";
      }}
      onMouseLeave={(e) => {
        e.currentTarget.style.background = "transparent";
      }}
    >
      <div style={{ minWidth: 0, flex: 1 }}>
        <div style={{ fontSize: "0.8rem", fontWeight: 500, whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {entry.fileName}
        </div>
      </div>
      <span style={{ color: "var(--accent)", fontSize: "0.7rem", fontWeight: 600, flexShrink: 0 }}>
        {(entry.score * 100).toFixed(0)}%
      </span>
      <span style={{ color: "var(--text-secondary)", fontSize: "0.65rem", flexShrink: 0 }}>
        {entry.coChangeCount} co-changes
      </span>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main DetailPanel component
// ---------------------------------------------------------------------------

export default function DetailPanel({
  nodeId,
  nodeName,
  nodeKind,
  nodeFilePath,
  onClose,
  onNavigateToNode,
  onNavigateToProcess,
  onRegisterCycleSection,
}: DetailPanelProps) {
  const { data, loading } = useNodeContext(nodeId);
  const badge = getBadge(nodeKind);

  // Tab cycling state
  const [activeSectionIndex, setActiveSectionIndex] = useState<number | null>(null);

  const cycleSection = useCallback(() => {
    setActiveSectionIndex((prev) => (prev === null ? 0 : (prev + 1) % SECTION_COUNT));
  }, []);

  // Register the cycle function with the parent
  useEffect(() => {
    onRegisterCycleSection?.(cycleSection);
  }, [cycleSection, onRegisterCycleSection]);

  // Reset active section index when nodeId changes (navigated to different node)
  useEffect(() => {
    setActiveSectionIndex(null);
  }, [nodeId]);

  return (
    <div
      style={{
        position: "fixed",
        top: 0,
        right: 0,
        width: "var(--panel-width, 400px)",
        height: "100vh",
        background: "var(--bg-secondary)",
        borderLeft: "1px solid var(--border)",
        boxShadow: "var(--shadow-panel, 0 0 40px rgba(0, 0, 0, 0.5))",
        overflowY: "auto",
        zIndex: 20,
        display: "flex",
        flexDirection: "column",
      }}
    >
      {/* Header */}
      <div
        style={{
          padding: "0.85rem 1rem",
          background: "var(--bg-tertiary, #1a2029)",
          borderBottom: "1px solid var(--border)",
          display: "flex",
          flexDirection: "column",
          gap: "0.35rem",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", minWidth: 0, flex: 1 }}>
            <span
              style={{
                display: "inline-flex",
                alignItems: "center",
                justifyContent: "center",
                width: "24px",
                height: "24px",
                borderRadius: "4px",
                background: badge.color + "22",
                color: badge.color,
                fontSize: "0.7rem",
                fontWeight: 600,
                flexShrink: 0,
              }}
            >
              {badge.label}
            </span>
            <span
              style={{
                fontWeight: 600,
                fontSize: "0.95rem",
                whiteSpace: "nowrap",
                overflow: "hidden",
                textOverflow: "ellipsis",
              }}
            >
              {nodeName}
            </span>
          </div>
          <button
            onClick={onClose}
            style={{
              background: "transparent",
              border: "none",
              color: "var(--text-secondary)",
              cursor: "pointer",
              fontSize: "1.1rem",
              padding: "0.25rem",
              lineHeight: 1,
              flexShrink: 0,
            }}
            title="Close panel"
          >
            &times;
          </button>
        </div>
        <div
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.7rem",
            fontFamily: "var(--font-mono, monospace)",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {nodeFilePath}
        </div>
      </div>

      {!loading && data && (
        <div style={{
          padding: "0.5rem 0.75rem",
          borderBottom: "1px solid var(--border, #232d3b)",
          background: data.deadCode.isDead
            ? "var(--color-dead-bg, rgba(248, 113, 113, 0.1))"
            : "var(--color-alive-bg, rgba(52, 211, 153, 0.08))",
          display: "flex",
          alignItems: "center",
          gap: "0.5rem",
          fontSize: "0.8rem",
        }}>
          <div style={{
            width: 8, height: 8, borderRadius: "50%",
            background: data.deadCode.isDead ? "var(--color-dead, #f87171)" : "var(--color-alive, #34d399)",
          }} />
          <span style={{
            fontWeight: 600,
            color: data.deadCode.isDead ? "var(--color-dead, #f87171)" : "var(--color-alive, #34d399)",
          }}>
            {data.deadCode.isDead ? "Dead Code" : "Alive"}
          </span>
          {data.deadCode.isDead && data.deadCode.reason && (
            <span style={{ color: "var(--text-secondary, #7d8a9a)", fontSize: "0.75rem" }}>
              — {data.deadCode.reason}
            </span>
          )}
        </div>
      )}

      {/* Content */}
      {loading && (
        <div style={{ padding: "1rem", color: "var(--text-secondary)", fontSize: "0.85rem" }}>
          Loading...
        </div>
      )}

      {!loading && !data && (
        <div style={{ padding: "1rem", color: "var(--text-secondary)", fontSize: "0.85rem" }}>
          No backend connection
        </div>
      )}

      {!loading && data && (
        <div style={{ flex: 1 }}>
          {/* 1. Callers */}
          <AccordionSection title="Callers" count={data.callers.length} forceOpen={activeSectionIndex === 0}>
            {data.callers.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No callers found
              </div>
            ) : (
              data.callers.map((node) => (
                <RelatedNodeItem
                  key={node.id}
                  node={node}
                  onClick={() => onNavigateToNode(node.id)}
                  showConfidence
                />
              ))
            )}
          </AccordionSection>

          {/* 2. Callees */}
          <AccordionSection title="Callees" count={data.callees.length} forceOpen={activeSectionIndex === 1}>
            {data.callees.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No callees found
              </div>
            ) : (
              data.callees.map((node) => (
                <RelatedNodeItem
                  key={node.id}
                  node={node}
                  onClick={() => onNavigateToNode(node.id)}
                  showConfidence
                />
              ))
            )}
          </AccordionSection>

          {/* 3. Processes */}
          <AccordionSection title="Processes" count={data.processes.length} forceOpen={activeSectionIndex === 2}>
            {data.processes.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No processes found
              </div>
            ) : (
              data.processes.map((process) => (
                <ProcessItem
                  key={process.id}
                  process={process}
                  onClick={() => onNavigateToProcess(process.id, process.name)}
                />
              ))
            )}
          </AccordionSection>

          {/* 4. Community */}
          <AccordionSection title="Community" count={data.community ? 1 : 0} forceOpen={activeSectionIndex === 3}>
            {!data.community ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No community membership
              </div>
            ) : (
              <div
                onClick={() => onNavigateToNode(data.community!.id)}
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: "0.5rem",
                  padding: "0.35rem 0.25rem",
                  cursor: "pointer",
                  borderRadius: "4px",
                  transition: "background 0.1s",
                }}
                onMouseEnter={(e) => {
                  e.currentTarget.style.background = "var(--bg-tertiary)";
                }}
                onMouseLeave={(e) => {
                  e.currentTarget.style.background = "transparent";
                }}
              >
                <span
                  style={{
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    width: "20px",
                    height: "20px",
                    borderRadius: "3px",
                    background: "#83c5be22",
                    color: "#83c5be",
                    fontSize: "0.6rem",
                    fontWeight: 600,
                    flexShrink: 0,
                  }}
                >
                  Co
                </span>
                <span style={{ fontSize: "0.8rem", fontWeight: 500 }}>
                  {data.community.name}
                </span>
              </div>
            )}
          </AccordionSection>

          {/* 5. Types */}
          <AccordionSection title="Types" count={data.types.length} forceOpen={activeSectionIndex === 4}>
            {data.types.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No type references found
              </div>
            ) : (
              data.types.map((node) => (
                <RelatedNodeItem
                  key={node.id}
                  node={node}
                  onClick={() => onNavigateToNode(node.id)}
                />
              ))
            )}
          </AccordionSection>

          {/* 6. Heritage */}
          <AccordionSection
            title="Heritage"
            count={data.heritage.extends.length + data.heritage.implements.length}
            forceOpen={activeSectionIndex === 5}
          >
            {data.heritage.extends.length === 0 && data.heritage.implements.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No inheritance relationships
              </div>
            ) : (
              <>
                {data.heritage.extends.length > 0 && (
                  <div>
                    <div style={{ color: "var(--text-secondary)", fontSize: "0.7rem", fontWeight: 600, padding: "0.25rem 0", textTransform: "uppercase" as const, letterSpacing: "0.05em" }}>
                      Extends
                    </div>
                    {data.heritage.extends.map((node) => (
                      <RelatedNodeItem
                        key={node.id}
                        node={node}
                        onClick={() => onNavigateToNode(node.id)}
                      />
                    ))}
                  </div>
                )}
                {data.heritage.implements.length > 0 && (
                  <div>
                    <div style={{ color: "var(--text-secondary)", fontSize: "0.7rem", fontWeight: 600, padding: "0.25rem 0", textTransform: "uppercase" as const, letterSpacing: "0.05em" }}>
                      Implements
                    </div>
                    {data.heritage.implements.map((node) => (
                      <RelatedNodeItem
                        key={node.id}
                        node={node}
                        onClick={() => onNavigateToNode(node.id)}
                      />
                    ))}
                  </div>
                )}
              </>
            )}
          </AccordionSection>

          {/* 7. Dead Code */}
          <AccordionSection title="Dead Code" count={data.deadCode.isDead ? 1 : 0} forceOpen={activeSectionIndex === 6}>
            <div style={{ padding: "0.25rem 0", fontSize: "0.8rem" }}>
              {data.deadCode.isDead ? (
                <div style={{ color: "#ef4444" }}>
                  <span style={{ fontWeight: 600 }}>Dead</span>
                  {data.deadCode.reason && (
                    <span style={{ color: "var(--text-secondary)", marginLeft: "0.5rem" }}>
                      {data.deadCode.reason}
                    </span>
                  )}
                </div>
              ) : (
                <span style={{ color: "#2a9d8f", fontWeight: 500 }}>Alive</span>
              )}
            </div>
          </AccordionSection>

          {/* 8. Coupling */}
          <AccordionSection title="Coupling" count={data.coupling.length} forceOpen={activeSectionIndex === 7}>
            {data.coupling.length === 0 ? (
              <div style={{ color: "var(--text-secondary)", fontSize: "0.75rem", padding: "0.25rem 0" }}>
                No coupling data
              </div>
            ) : (
              data.coupling.map((entry) => (
                <CouplingItem
                  key={entry.fileId}
                  entry={entry}
                  onClick={() => onNavigateToNode(entry.fileId)}
                />
              ))
            )}
          </AccordionSection>
        </div>
      )}
    </div>
  );
}
