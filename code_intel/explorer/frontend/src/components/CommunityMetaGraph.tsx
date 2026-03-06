import { useEffect, useState, useCallback, useMemo } from "react";
import Graph from "graphology";
import { SigmaContainer, useLoadGraph, useSigma, useRegisterEvents } from "@react-sigma/core";
import { useWorkerLayoutForceAtlas2 } from "@react-sigma/layout-forceatlas2";
import { inferSettings } from "graphology-layout-forceatlas2";
import "@react-sigma/core/lib/react-sigma.min.css";

import { useCommunityMetaGraph } from "../hooks/useCommunityMetaGraph";
import type { CommunityMetaNode } from "../types";

// ---------------------------------------------------------------------------
// Props
// ---------------------------------------------------------------------------

interface CommunityMetaGraphProps {
  onDrillDown: (communityId: string, communityName: string) => void;
  onSelectCommunity: (communityId: string | null) => void;
  selectedCommunityId: string | null;
}

// ---------------------------------------------------------------------------
// Inner component: MetaGraphLoader
// Loads the pre-built graphology Graph from the hook into sigma.
// ---------------------------------------------------------------------------

function MetaGraphLoader({
  graph,
  onGraphReady,
}: {
  graph: Graph;
  onGraphReady: () => void;
}) {
  const loadGraph = useLoadGraph();

  useEffect(() => {
    loadGraph(graph);
    onGraphReady();
  }, [graph, loadGraph, onGraphReady]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: MetaLayoutRunner
// Runs ForceAtlas2 in a web worker and stops after 3 seconds.
// ---------------------------------------------------------------------------

function MetaLayoutRunner({ graph }: { graph: Graph }) {
  const fa2Settings = graph.order > 0 ? inferSettings(graph) : {};
  const { start, stop } = useWorkerLayoutForceAtlas2({
    settings: fa2Settings,
  });

  useEffect(() => {
    if (graph.order === 0) return;

    start();
    const timer = setTimeout(() => {
      stop();
    }, 3000);

    return () => {
      clearTimeout(timer);
      stop();
    };
  }, [graph, start, stop]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: MetaGraphEvents
// Handles click/double-click for selection and drill-down.
// ---------------------------------------------------------------------------

function MetaGraphEvents({
  onSelect,
  onDrillDown,
}: {
  onSelect: (communityId: string | null) => void;
  onDrillDown: (communityId: string, communityName: string) => void;
}) {
  const sigma = useSigma();
  const registerEvents = useRegisterEvents();

  useEffect(() => {
    registerEvents({
      clickNode: ({ node }) => {
        const label = sigma.getGraph().getNodeAttribute(node, "label") as string;
        onSelect(node);
        // If already selected (second click), treat as drill-down
        // This is handled at the parent level via selectedCommunityId check
        void label;
      },
      doubleClickNode: ({ node, event }) => {
        event.original.preventDefault();
        const label = sigma.getGraph().getNodeAttribute(node, "label") as string;
        onDrillDown(node, label);
      },
      clickStage: () => {
        onSelect(null);
      },
    });
  }, [registerEvents, sigma, onSelect, onDrillDown]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: MetaGraphReducer
// Highlights the selected community node, dims others.
// ---------------------------------------------------------------------------

function MetaGraphReducer({
  selectedId,
}: {
  selectedId: string | null;
}) {
  const sigma = useSigma();

  useEffect(() => {
    sigma.setSetting("nodeReducer", (node, data) => {
      if (!selectedId) return data;

      const res = { ...data };
      if (node === selectedId) {
        res.highlighted = true;
        res.zIndex = 1;
      } else {
        res.color = "#333";
        res.label = "";
        res.zIndex = 0;
      }
      return res;
    });

    sigma.setSetting("edgeReducer", (edge, data) => {
      if (!selectedId) return data;

      const graph = sigma.getGraph();
      const source = graph.source(edge);
      const target = graph.target(edge);
      const res = { ...data };
      if (source !== selectedId && target !== selectedId) {
        res.hidden = true;
      }
      return res;
    });

    sigma.refresh();

    return () => {
      sigma.setSetting("nodeReducer", null);
      sigma.setSetting("edgeReducer", null);
      sigma.refresh();
    };
  }, [sigma, selectedId]);

  return null;
}

// ---------------------------------------------------------------------------
// Community info tooltip (floating panel for selected community)
// ---------------------------------------------------------------------------

function CommunityInfoPanel({
  community,
  onDrillDown,
}: {
  community: CommunityMetaNode;
  onDrillDown: () => void;
}) {
  return (
    <div
      style={{
        position: "absolute",
        top: "1rem",
        right: "1rem",
        zIndex: 20,
        background: "var(--bg-secondary, #161b22)",
        border: "1px solid var(--border, #30363d)",
        borderRadius: "8px",
        padding: "1rem",
        maxWidth: "320px",
        boxShadow: "0 4px 12px rgba(0, 0, 0, 0.4)",
      }}
    >
      <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", marginBottom: "0.5rem" }}>
        <span style={{ fontWeight: 600, fontSize: "1rem", color: "var(--text-primary, #e6edf3)" }}>
          {community.name}
        </span>
        <span
          style={{
            background: "rgba(88, 166, 255, 0.15)",
            color: "var(--accent, #58a6ff)",
            fontSize: "0.75rem",
            padding: "0.1rem 0.4rem",
            borderRadius: "8px",
            fontWeight: 500,
          }}
        >
          {community.memberCount} members
        </span>
      </div>

      {community.intent && (
        <p style={{ color: "var(--text-secondary, #8b949e)", fontSize: "0.85rem", marginBottom: "0.5rem", lineHeight: 1.4 }}>
          {community.intent}
        </p>
      )}

      {community.topSymbols.length > 0 && (
        <div style={{ marginBottom: "0.4rem" }}>
          <span style={{ color: "var(--text-secondary, #8b949e)", fontSize: "0.7rem", textTransform: "uppercase", letterSpacing: "0.05em" }}>
            Top symbols
          </span>
          <p style={{ fontSize: "0.8rem", color: "var(--accent, #58a6ff)", fontFamily: "monospace" }}>
            {community.topSymbols.slice(0, 3).join(", ")}
          </p>
        </div>
      )}

      {community.directories.length > 0 && (
        <div style={{ marginBottom: "0.6rem" }}>
          <span style={{ color: "var(--text-secondary, #8b949e)", fontSize: "0.7rem", textTransform: "uppercase", letterSpacing: "0.05em" }}>
            Directories
          </span>
          <p style={{ fontSize: "0.75rem", color: "var(--text-secondary, #8b949e)", fontFamily: "monospace" }}>
            {community.directories.slice(0, 2).join(", ")}
          </p>
        </div>
      )}

      <button
        onClick={onDrillDown}
        style={{
          width: "100%",
          background: "var(--accent, #58a6ff)",
          color: "#fff",
          border: "none",
          borderRadius: "6px",
          padding: "0.5rem 1rem",
          cursor: "pointer",
          fontSize: "0.85rem",
          fontWeight: 600,
        }}
      >
        Explore Community
      </button>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main CommunityMetaGraph component
// ---------------------------------------------------------------------------

export default function CommunityMetaGraph({
  onDrillDown,
  onSelectCommunity,
  selectedCommunityId,
}: CommunityMetaGraphProps) {
  const { graph, communities, loading } = useCommunityMetaGraph();
  const [graphReady, setGraphReady] = useState(false);

  const handleGraphReady = useCallback(() => {
    setGraphReady(true);
  }, []);

  // Look up the selected community's metadata for the info panel
  const selectedCommunity = useMemo(() => {
    if (!selectedCommunityId) return null;
    return communities.find((c) => c.id === selectedCommunityId) ?? null;
  }, [selectedCommunityId, communities]);

  if (loading || !graph) {
    return (
      <div
        style={{
          width: "100%",
          height: "100vh",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          color: "var(--text-secondary, #8b949e)",
          fontSize: "1rem",
        }}
      >
        Loading community graph...
      </div>
    );
  }

  return (
    <div style={{ width: "100%", height: "100%", position: "relative" }}>
      <SigmaContainer
        style={{
          width: "100%",
          height: "100%",
          background: "var(--bg-primary, #0d1117)",
        }}
        settings={{
          allowInvalidContainer: true,
          defaultNodeColor: "#666",
          defaultEdgeColor: "#333",
          defaultEdgeType: "arrow",
          labelRenderedSizeThreshold: 6,
          renderEdgeLabels: false,
          labelFont: "-apple-system, BlinkMacSystemFont, sans-serif",
          labelSize: 14,
          labelColor: { color: "#e6edf3" },
          stagePadding: 50,
          zIndex: true,
          defaultNodeType: "circle",
        }}
      >
        <MetaGraphLoader graph={graph} onGraphReady={handleGraphReady} />
        {graphReady && <MetaLayoutRunner graph={graph} />}
        <MetaGraphEvents
          onSelect={onSelectCommunity}
          onDrillDown={onDrillDown}
        />
        <MetaGraphReducer selectedId={selectedCommunityId} />
      </SigmaContainer>

      {selectedCommunity && (
        <CommunityInfoPanel
          community={selectedCommunity}
          onDrillDown={() => onDrillDown(selectedCommunity.id, selectedCommunity.name)}
        />
      )}
    </div>
  );
}
