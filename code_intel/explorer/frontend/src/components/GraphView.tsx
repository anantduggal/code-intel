import { useEffect, useRef, useState, useCallback, useMemo } from "react";
import Graph from "graphology";
import { SigmaContainer, useLoadGraph, useSigma, useRegisterEvents } from "@react-sigma/core";
import { useWorkerLayoutForceAtlas2 } from "@react-sigma/layout-forceatlas2";
import { inferSettings } from "graphology-layout-forceatlas2";
import circular from "graphology-layout/circular";
import { createNodeBorderProgram } from "@sigma/node-border";
import { NodeCircleProgram } from "sigma/rendering";
import "@react-sigma/core/lib/react-sigma.min.css";

import type { FilterState, GraphNode, GraphEdge } from "../types";
import { useGraphData, fetchNodeNeighbors } from "../hooks/useGraphData";
import { useDeadNodes } from "../hooks/useDeadNodes";
import { useFilters } from "../hooks/useFilters";
import { getNodeColor } from "../utils/colors";
import FocusOverlay from "./FocusOverlay";
import FilterPanel from "./FilterPanel";
import DetailPanel from "./DetailPanel";

interface GraphViewProps {
  communityId: string | null;
  focusNodeId?: string;
  onBack: () => void;
  onSelectNode?: (nodeId: string | null) => void;
  onNavigateToProcess?: (processId: string, processName: string) => void;
  filters: FilterState;
  onFiltersChange: (filters: FilterState) => void;
  onRegisterArrowNav?: (fn: (direction: "up" | "down" | "left" | "right") => void) => void;
  onRegisterCycleSection?: (fn: () => void) => void;
}

const DeadCodeProgram = createNodeBorderProgram({
  borders: [
    { size: { value: 0.2 }, color: { value: "#f87171" } },
    { size: { value: 0.05 }, color: { value: "#0a0e14" } },
    { size: { value: 0.15 }, color: { value: "#f87171" } },
  ],
});

const TransitiveDeadProgram = createNodeBorderProgram({
  borders: [
    { size: { value: 0.2 }, color: { value: "#fb923c" } },
    { size: { value: 0.05 }, color: { value: "#0a0e14" } },
    { size: { value: 0.15 }, color: { value: "#fb923c" } },
  ],
});

// ---------------------------------------------------------------------------
// Inner component: GraphLoader
// Loads graph data into sigma using useLoadGraph.
// Accepts pre-filtered nodes/edges from parent. Rebuilds graph on data change.
// Uses HSL color system (community hue + kind shade).
// Must be a child of SigmaContainer to access sigma context.
// ---------------------------------------------------------------------------

function GraphLoader({
  nodes,
  edges,
  onGraphReady,
}: {
  nodes: GraphNode[];
  edges: GraphEdge[];
  onGraphReady: (graph: Graph) => void;
}) {
  const loadGraph = useLoadGraph();
  const graphRef = useRef<Graph | null>(null);

  useEffect(() => {
    if (nodes.length === 0) return;

    const graph = new Graph();

    // Add nodes with HSL colors
    for (const node of nodes) {
      graph.addNode(node.id, {
        label: node.name,
        size: 5, // default; updated after edges are added
        color: getNodeColor(node.community_id, node.kind),
        x: 0,
        y: 0,
      });
    }

    // Add edges (skip duplicates and self-loops)
    const edgeSet = new Set<string>();
    for (const edge of edges) {
      if (edge.source_id === edge.target_id) continue;
      if (!graph.hasNode(edge.source_id) || !graph.hasNode(edge.target_id)) continue;
      const key = `${edge.source_id}->${edge.target_id}`;
      if (edgeSet.has(key)) continue;
      edgeSet.add(key);
      graph.addEdge(edge.source_id, edge.target_id, {
        type: "arrow",
      });
    }

    // Assign initial circular positions (prevents NaN in layout)
    circular.assign(graph);

    // Compute degree-based sizing after all edges are added
    graph.forEachNode((node) => {
      const degree = graph.degree(node);
      graph.setNodeAttribute(
        node,
        "size",
        Math.max(5, Math.min(25, Math.sqrt(degree) * 3)),
      );
    });

    loadGraph(graph);
    graphRef.current = graph;
    onGraphReady(graph);
  }, [nodes, edges, loadGraph, onGraphReady]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: LayoutRunner
// Starts ForceAtlas2 in a web worker and stops after 3 seconds.
// Enables Barnes-Hut optimization for graphs with >200 nodes.
// Accepts a layoutKey to re-trigger layout when filtered data changes.
// ---------------------------------------------------------------------------

function LayoutRunner({ graph, layoutKey }: { graph: Graph | null; layoutKey: number }) {
  const fa2Settings = graph && graph.order > 0
    ? {
        ...inferSettings(graph),
        barnesHutOptimize: graph.order > 200,
        barnesHutTheta: 0.5,
      }
    : {};
  const { start, stop } = useWorkerLayoutForceAtlas2({
    settings: fa2Settings,
  });

  useEffect(() => {
    if (!graph || graph.order === 0) return;

    start();
    const timer = setTimeout(() => {
      stop();
    }, 3000);

    return () => {
      clearTimeout(timer);
      stop();
    };
  }, [graph, start, stop, layoutKey]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: GraphEvents
// Handles click events and focus mode logic.
// ---------------------------------------------------------------------------

function GraphEvents({
  graph,
  focusedNode,
  setFocusedNode,
  setNeighbors,
  setFocusedNodeName,
  onSelectNode,
}: {
  graph: Graph | null;
  focusedNode: string | null;
  setFocusedNode: (node: string | null) => void;
  setNeighbors: (neighbors: Set<string>) => void;
  setFocusedNodeName: (name: string | null) => void;
  onSelectNode?: (nodeId: string | null) => void;
}) {
  const sigma = useSigma();
  const registerEvents = useRegisterEvents();

  useEffect(() => {
    registerEvents({
      clickNode: ({ node }) => {
        if (!graph) return;
        if (focusedNode === node) {
          // Toggle off if already focused
          setFocusedNode(null);
          setNeighbors(new Set());
          setFocusedNodeName(null);
          onSelectNode?.(null);
        } else {
          setFocusedNode(node);
          setNeighbors(new Set(graph.neighbors(node)));
          setFocusedNodeName(graph.getNodeAttribute(node, "label") as string);
          onSelectNode?.(node);

          // Animate camera to the node position
          const nodeData = sigma.getNodeDisplayData(node);
          if (nodeData) {
            sigma.getCamera().animate(
              { x: nodeData.x, y: nodeData.y, ratio: 0.15 },
              { duration: 500 },
            );
          }
        }
      },
      clickStage: () => {
        setFocusedNode(null);
        setNeighbors(new Set());
        setFocusedNodeName(null);
        onSelectNode?.(null);
      },
    });
  }, [registerEvents, graph, sigma, focusedNode, setFocusedNode, setNeighbors, setFocusedNodeName, onSelectNode]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: ExpandHandler
// Handles double-click-to-expand by fetching and merging neighbor nodes.
// ---------------------------------------------------------------------------

function ExpandHandler({
  graph,
  setLayoutKey,
}: {
  graph: Graph | null;
  setLayoutKey: React.Dispatch<React.SetStateAction<number>>;
}) {
  const sigma = useSigma();
  const registerEvents = useRegisterEvents();

  useEffect(() => {
    registerEvents({
      doubleClickNode: async ({ node }) => {
        if (!graph) return;

        const neighborData = await fetchNodeNeighbors(node);

        // Merge new nodes into existing graph
        const sourceDisplay = sigma.getNodeDisplayData(node);
        const cx = sourceDisplay?.x ?? 0;
        const cy = sourceDisplay?.y ?? 0;

        for (const n of neighborData.nodes) {
          if (!graph.hasNode(n.id)) {
            graph.addNode(n.id, {
              label: n.name,
              size: 5,
              color: getNodeColor(n.community_id, n.kind),
              x: cx + (Math.random() - 0.5) * 100,
              y: cy + (Math.random() - 0.5) * 100,
            });
          }
        }

        for (const e of neighborData.edges) {
          if (graph.hasNode(e.source_id) && graph.hasNode(e.target_id)) {
            const key = `${e.source_id}->${e.target_id}`;
            if (!graph.hasEdge(key)) {
              try {
                graph.addEdgeWithKey(key, e.source_id, e.target_id, { type: "arrow" });
              } catch {
                // Edge may already exist with different key
              }
            }
          }
        }

        // Update degree-based sizing for affected nodes
        const affected = new Set([node, ...neighborData.nodes.map((n) => n.id)]);
        for (const nId of affected) {
          if (graph.hasNode(nId)) {
            const degree = graph.degree(nId);
            graph.setNodeAttribute(nId, "size", Math.max(5, Math.min(25, Math.sqrt(degree) * 3)));
          }
        }

        // Briefly restart layout for new nodes to find positions
        setLayoutKey((k) => k + 1);
      },
    });
  }, [registerEvents, graph, sigma, setLayoutKey]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: GraphReducer
// Unified node/edge reducer composing: dead code markers
// and focus mode dimming into a single nodeReducer.
// Filter hiding is no longer needed here since filtering happens at data level.
// ---------------------------------------------------------------------------

function GraphReducer({
  graph,
  focusedNode,
  neighbors,
  deadNodeIds,
}: {
  graph: Graph | null;
  focusedNode: string | null;
  neighbors: Set<string>;
  deadNodeIds: Set<string>;
}) {
  const sigma = useSigma();

  useEffect(() => {
    if (!graph) return;

    sigma.setSetting("nodeReducer", (node, data) => {
      const res = { ...data };

      // 1. Dead code markers -- red border ring via @sigma/node-border
      if (deadNodeIds.has(node)) {
        res.type = "border";
        res.color = (data.color ?? "#666") + "88";
      }

      // 2. Focus mode dimming
      if (focusedNode) {
        if (node === focusedNode) {
          res.highlighted = true;
          res.zIndex = 1;
        } else if (neighbors.has(node)) {
          // Keep visible (dead code border still applies if set above)
        } else {
          res.label = "";
          res.color = "#2a2a2a";
          res.zIndex = 0;
        }
      }

      return res;
    });

    sigma.setSetting("edgeReducer", (edge, data) => {
      const res = { ...data };
      if (focusedNode && graph) {
        const source = graph.source(edge);
        const target = graph.target(edge);
        if (source !== focusedNode && target !== focusedNode) {
          res.hidden = true;
        }
      }
      return res;
    });

    // Trigger a re-render to apply reducers
    sigma.refresh();

    return () => {
      sigma.setSetting("nodeReducer", null);
      sigma.setSetting("edgeReducer", null);
      sigma.refresh();
    };
  }, [sigma, graph, focusedNode, neighbors, deadNodeIds]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: FocusFromSearch
// Watches focusNodeId prop and activates focus + camera animation.
// ---------------------------------------------------------------------------

function FocusFromSearch({
  graph,
  focusNodeId,
  setFocusedNode,
  setNeighbors,
  setFocusedNodeName,
  onSelectNode,
}: {
  graph: Graph | null;
  focusNodeId?: string;
  setFocusedNode: (node: string | null) => void;
  setNeighbors: (neighbors: Set<string>) => void;
  setFocusedNodeName: (name: string | null) => void;
  onSelectNode?: (nodeId: string | null) => void;
}) {
  const sigma = useSigma();

  useEffect(() => {
    if (!focusNodeId || !graph || !graph.hasNode(focusNodeId)) return;

    // Small delay to let graph render and layout settle
    const timer = setTimeout(() => {
      setFocusedNode(focusNodeId);
      setNeighbors(new Set(graph.neighbors(focusNodeId)));
      setFocusedNodeName(graph.getNodeAttribute(focusNodeId, "label") as string);
      onSelectNode?.(focusNodeId);

      const nodeData = sigma.getNodeDisplayData(focusNodeId);
      if (nodeData) {
        sigma.getCamera().animate(
          { x: nodeData.x, y: nodeData.y, ratio: 0.15 },
          { duration: 500 },
        );
      }
    }, 500);

    return () => clearTimeout(timer);
  }, [focusNodeId, graph, sigma, setFocusedNode, setNeighbors, setFocusedNodeName, onSelectNode]);

  return null;
}

// ---------------------------------------------------------------------------
// Inner component: ArrowNav
// Implements spatial arrow key navigation between connected nodes.
// Registers a navigateByArrow function via the onRegister callback.
// ---------------------------------------------------------------------------

function ArrowNav({
  graph,
  focusedNode,
  setFocusedNode,
  setNeighbors,
  setFocusedNodeName,
  onSelectNode,
  onRegister,
}: {
  graph: Graph | null;
  focusedNode: string | null;
  setFocusedNode: (node: string | null) => void;
  setNeighbors: (neighbors: Set<string>) => void;
  setFocusedNodeName: (name: string | null) => void;
  onSelectNode?: (nodeId: string | null) => void;
  onRegister?: (fn: (direction: "up" | "down" | "left" | "right") => void) => void;
}) {
  const sigma = useSigma();

  // Stable ref to current focusedNode for the navigation function
  const focusedNodeRef = useRef<string | null>(null);
  focusedNodeRef.current = focusedNode;

  const navigate = useCallback(
    (direction: "up" | "down" | "left" | "right") => {
      const current = focusedNodeRef.current;
      if (!graph || !current || !graph.hasNode(current)) return;

      const currentData = sigma.getNodeDisplayData(current);
      if (!currentData) return;

      const neighborIds = graph.neighbors(current);
      if (neighborIds.length === 0) return;

      let bestNode: string | null = null;
      let bestScore = -Infinity;

      for (const nId of neighborIds) {
        const nData = sigma.getNodeDisplayData(nId);
        if (!nData) continue;

        const dx = nData.x - currentData.x;
        const dy = nData.y - currentData.y;

        let score: number;
        switch (direction) {
          case "right":
            score = dx;
            break;
          case "left":
            score = -dx;
            break;
          case "down":
            score = dy;
            break;
          case "up":
            score = -dy;
            break;
        }

        if (score > 0 && score > bestScore) {
          bestScore = score;
          bestNode = nId;
        }
      }

      if (bestNode) {
        setFocusedNode(bestNode);
        setNeighbors(new Set(graph.neighbors(bestNode)));
        setFocusedNodeName(graph.getNodeAttribute(bestNode, "label") as string);
        onSelectNode?.(bestNode);

        const nodeData = sigma.getNodeDisplayData(bestNode);
        if (nodeData) {
          sigma.getCamera().animate(
            { x: nodeData.x, y: nodeData.y, ratio: 0.15 },
            { duration: 300 },
          );
        }
      }
    },
    [graph, sigma, setFocusedNode, setNeighbors, setFocusedNodeName, onSelectNode],
  );

  useEffect(() => {
    onRegister?.(navigate);
  }, [navigate, onRegister]);

  return null;
}

// ---------------------------------------------------------------------------
// Legend component
// ---------------------------------------------------------------------------

function GraphLegend() {
  const items = [
    { color: "#4da6ff", label: "Function", shape: "circle" },
    { color: "#c084fc", label: "Class", shape: "circle" },
    { color: "#34d399", label: "Method", shape: "circle" },
    { color: "#f472b6", label: "Endpoint", shape: "circle" },
    { color: "#fb923c", label: "Workflow", shape: "circle" },
    { color: "#22d3ee", label: "Activity", shape: "circle" },
  ];
  const statusItems = [
    { color: "#34d399", label: "Alive", border: false },
    { color: "#f87171", label: "Dead", border: true },
  ];

  return (
    <div
      style={{
        position: "absolute",
        bottom: "1rem",
        left: "1rem",
        zIndex: 10,
        background: "rgba(10, 14, 20, 0.9)",
        border: "1px solid var(--border, #232d3b)",
        borderRadius: "8px",
        padding: "0.6rem 0.8rem",
        backdropFilter: "blur(8px)",
        display: "flex",
        flexDirection: "column",
        gap: "0.4rem",
        fontSize: "0.7rem",
      }}
    >
      <div style={{ display: "flex", flexWrap: "wrap", gap: "0.5rem" }}>
        {items.map((item) => (
          <div key={item.label} style={{ display: "flex", alignItems: "center", gap: "4px" }}>
            <div
              style={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                background: item.color,
              }}
            />
            <span style={{ color: "var(--text-secondary, #7d8a9a)" }}>{item.label}</span>
          </div>
        ))}
      </div>
      <div
        style={{
          borderTop: "1px solid var(--border, #232d3b)",
          paddingTop: "0.35rem",
          display: "flex",
          gap: "0.8rem",
        }}
      >
        {statusItems.map((item) => (
          <div key={item.label} style={{ display: "flex", alignItems: "center", gap: "4px" }}>
            <div
              style={{
                width: 8,
                height: 8,
                borderRadius: "50%",
                background: item.border ? "transparent" : item.color,
                border: item.border ? `2px solid ${item.color}` : "none",
                opacity: item.border ? 0.7 : 1,
              }}
            />
            <span style={{ color: "var(--text-secondary, #7d8a9a)" }}>{item.label}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

// ---------------------------------------------------------------------------
// Main GraphView component
// ---------------------------------------------------------------------------

export default function GraphView({ communityId, focusNodeId, onBack, onSelectNode, onNavigateToProcess, filters, onFiltersChange, onRegisterArrowNav, onRegisterCycleSection }: GraphViewProps) {
  const [graph, setGraph] = useState<Graph | null>(null);
  const [focusedNode, setFocusedNode] = useState<string | null>(null);
  const [neighbors, setNeighbors] = useState<Set<string>>(new Set());
  const [focusedNodeName, setFocusedNodeName] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [layoutKey, setLayoutKey] = useState(0);

  // Fetch full graph data at GraphView level so useFilters can access it
  const { nodes: allNodes, edges: allEdges, loading, totalCount, loadedCount, hasMore, loadMore } = useGraphData(communityId);
  const { deadNodeIds } = useDeadNodes();

  // Compute filtered nodes/edges and filter options from full dataset
  const { filteredNodes, filteredEdges, filterOptions } = useFilters(allNodes, allEdges, filters);

  // Build a lookup map from node ID to GraphNode metadata for the detail panel
  const nodeMap = useMemo(() => {
    const map = new Map<string, GraphNode>();
    for (const node of allNodes) {
      map.set(node.id, node);
    }
    return map;
  }, [allNodes]);

  const selectedNodeData = selectedNodeId ? nodeMap.get(selectedNodeId) ?? null : null;

  const handleGraphReady = useCallback((g: Graph) => {
    setGraph(g);
    // Increment layout key to trigger ForceAtlas2 restart on graph rebuild
    setLayoutKey((k) => k + 1);
  }, []);

  // Combined select handler: updates both local selectedNodeId and parent onSelectNode
  const handleSelectNode = useCallback((nodeId: string | null) => {
    setSelectedNodeId(nodeId);
    onSelectNode?.(nodeId);
  }, [onSelectNode]);

  // Navigate to a node from the detail panel
  const handleNavigateToNode = useCallback((targetNodeId: string) => {
    if (!graph || !graph.hasNode(targetNodeId)) return;

    setFocusedNode(targetNodeId);
    setNeighbors(new Set(graph.neighbors(targetNodeId)));
    setFocusedNodeName(graph.getNodeAttribute(targetNodeId, "label") as string);
    setSelectedNodeId(targetNodeId);
    onSelectNode?.(targetNodeId);
  }, [graph, onSelectNode]);

  // Close the detail panel
  const handleClosePanel = useCallback(() => {
    setSelectedNodeId(null);
    setFocusedNode(null);
    setNeighbors(new Set());
    setFocusedNodeName(null);
    onSelectNode?.(null);
  }, [onSelectNode]);

  const panelOpen = selectedNodeData !== null;

  return (
    <div style={{ position: "relative", width: "100%", height: "100vh", display: "flex", flexDirection: "column" }}>
      {/* Filter toolbar */}
      <FilterPanel filters={filters} onFiltersChange={onFiltersChange} options={filterOptions} />

      {/* Graph area + optional detail panel */}
      <div style={{ flex: 1, position: "relative", display: "flex", minHeight: 0 }}>
        {/* Sigma graph container -- shrinks when panel is open */}
        <div style={{ flex: 1, position: "relative", height: "100%", width: panelOpen ? "calc(100% - 360px)" : "100%", transition: "width 0.2s ease" }}>
          {/* Back button */}
          <button
            onClick={onBack}
            style={{
              position: "absolute",
              top: "0.75rem",
              left: "0.75rem",
              zIndex: 10,
              background: "rgba(10, 14, 20, 0.85)",
              color: "var(--text-primary, #e8edf4)",
              border: "1px solid var(--border, #232d3b)",
              borderRadius: "8px",
              padding: "0.4rem 0.8rem",
              cursor: "pointer",
              fontSize: "0.8rem",
              fontWeight: 500,
              backdropFilter: "blur(8px)",
              display: "flex",
              alignItems: "center",
              gap: "0.3rem",
            }}
          >
            ← Back
          </button>

          <GraphLegend />


          <div style={{ position: "absolute", bottom: "1rem", right: "1rem", zIndex: 10, display: "flex", alignItems: "center", gap: "0.5rem" }}>
            <div style={{ background: "rgba(10, 14, 20, 0.9)", border: "1px solid var(--border, #232d3b)", borderRadius: "8px", padding: "0.5rem 0.8rem", backdropFilter: "blur(8px)", fontSize: "0.75rem", color: "var(--text-secondary, #7d8a9a)" }}>
              {loadedCount} of {totalCount ? totalCount.toLocaleString() : "?"} symbols
            </div>
            {hasMore && (
              <button onClick={loadMore} style={{ background: "var(--accent-dim)", color: "var(--accent)", border: "1px solid var(--accent)", borderRadius: "8px", padding: "0.5rem 0.8rem", cursor: "pointer", fontSize: "0.75rem", fontWeight: 500 }}>
                Load More
              </button>
            )}
          </div>

          {/* Focus overlay */}
          <FocusOverlay nodeName={focusedNodeName} />

          {/* Sigma container */}
          {!loading && (
            <SigmaContainer
              style={{
                width: "100%",
                height: "100%",
                background: "var(--bg-primary, #0a0e14)",
              }}
              settings={{
                allowInvalidContainer: true,
                defaultNodeColor: "#666",
                defaultEdgeColor: "#333",
                defaultEdgeType: "arrow",
                labelRenderedSizeThreshold: 12,
                renderEdgeLabels: false,
                labelFont: "-apple-system, BlinkMacSystemFont, sans-serif",
                labelSize: 14,
                labelColor: { color: "#e6edf3" },
                stagePadding: 30,
                zIndex: true,
                nodeProgramClasses: {
                  circle: NodeCircleProgram,
                  border: DeadCodeProgram,
                  "border-transitive": TransitiveDeadProgram,
                },
              }}
            >
              <GraphLoader nodes={filteredNodes} edges={filteredEdges} onGraphReady={handleGraphReady} />
              <LayoutRunner graph={graph} layoutKey={layoutKey} />
              <GraphEvents
                graph={graph}
                focusedNode={focusedNode}
                setFocusedNode={setFocusedNode}
                setNeighbors={setNeighbors}
                setFocusedNodeName={setFocusedNodeName}
                onSelectNode={handleSelectNode}
              />
              <ExpandHandler
                graph={graph}
                setLayoutKey={setLayoutKey}
              />
              <GraphReducer
                graph={graph}
                focusedNode={focusedNode}
                neighbors={neighbors}
                deadNodeIds={deadNodeIds}
              />
              <FocusFromSearch
                graph={graph}
                focusNodeId={focusNodeId}
                setFocusedNode={setFocusedNode}
                setNeighbors={setNeighbors}
                setFocusedNodeName={setFocusedNodeName}
                onSelectNode={handleSelectNode}
              />
              <ArrowNav
                graph={graph}
                focusedNode={focusedNode}
                setFocusedNode={setFocusedNode}
                setNeighbors={setNeighbors}
                setFocusedNodeName={setFocusedNodeName}
                onSelectNode={handleSelectNode}
                onRegister={onRegisterArrowNav}
              />
            </SigmaContainer>
          )}
        </div>

        {/* Detail panel sidebar */}
        {selectedNodeData && (
          <DetailPanel
            nodeId={selectedNodeData.id}
            nodeName={selectedNodeData.name}
            nodeKind={selectedNodeData.kind}
            nodeFilePath={selectedNodeData.file_path}
            onClose={handleClosePanel}
            onNavigateToNode={handleNavigateToNode}
            onNavigateToProcess={onNavigateToProcess ?? (() => {})}
            onRegisterCycleSection={onRegisterCycleSection}
          />
        )}
      </div>
    </div>
  );
}
