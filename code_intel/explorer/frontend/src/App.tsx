import { useState, useCallback, useRef, useMemo } from "react";
import type { View, FilterState, BreadcrumbItem, NavigationLevel } from "./types";
import { DEFAULT_FILTER_STATE } from "./types";
import { useUrlState } from "./hooks/useUrlState";
import { useKeyboardNav } from "./hooks/useKeyboardNav";
import CommunityMetaGraph from "./components/CommunityMetaGraph";
import Breadcrumb from "./components/Breadcrumb";
import SearchBar from "./components/SearchBar";
import GraphView from "./components/GraphView";
import ProcessView from "./components/ProcessView";
import ShortcutHelp from "./components/ShortcutHelp";

export default function App() {
  const [view, setView] = useState<View>({ kind: "landing" });
  const [filters, setFilters] = useState<FilterState>(DEFAULT_FILTER_STATE);
  const [selectedNode, setSelectedNode] = useState<string | null>(null);
  const [communityName, setCommunityName] = useState<string | null>(null);
  const [selectedMetaCommunity, setSelectedMetaCommunity] = useState<string | null>(null);
  const previousViewRef = useRef<View>({ kind: "landing" });

  const handleRestore = useCallback(
    (decoded: {
      view: View;
      filters: Partial<FilterState>;
      selectedNode: string | null;
    }) => {
      setView(decoded.view);
      setFilters({
        ...DEFAULT_FILTER_STATE,
        ...decoded.filters,
      });
      setSelectedNode(decoded.selectedNode);
    },
    [],
  );

  useUrlState(view, filters, selectedNode, handleRestore);

  // Navigate to process view from detail panel or community card
  const handleNavigateToProcess = useCallback(
    (processId: string, processName: string) => {
      previousViewRef.current = view;
      setView({ kind: "process", processId, processName });
    },
    [view],
  );

  // Navigate from process view back to graph view with a specific node selected
  const handleProcessNavigateToNode = useCallback(
    (nodeId: string) => {
      setSelectedNode(nodeId);
      setView({ kind: "all" });
    },
    [],
  );

  // Go back from process view to previous view
  const handleProcessBack = useCallback(() => {
    const prev = previousViewRef.current;
    // If previous view was a process too, go to landing
    if (prev.kind === "process") {
      setView({ kind: "landing" });
    } else {
      setView(prev);
    }
  }, []);

  // Breadcrumbs derived from current view state
  const breadcrumbs = useMemo<BreadcrumbItem[]>(() => {
    const root: BreadcrumbItem = { label: "All Communities", level: { kind: "root" } };
    switch (view.kind) {
      case "landing":
        return [root];
      case "community":
        return [root, { label: communityName ?? view.communityId, level: { kind: "community", communityId: view.communityId } }];
      case "all":
        return [root, { label: "Graph View", level: { kind: "root" } }];
      case "search":
        return [root, { label: "Search", level: { kind: "root" } }];
      case "process":
        return [root, { label: view.processName, level: { kind: "root" } }];
    }
  }, [view, communityName]);

  const handleBreadcrumbNavigate = useCallback((level: NavigationLevel) => {
    if (level.kind === "root") {
      setView({ kind: "landing" });
      setSelectedNode(null);
      setCommunityName(null);
      setSelectedMetaCommunity(null);
    } else if (level.kind === "community") {
      setView({ kind: "community", communityId: level.communityId });
      setSelectedNode(null);
    }
  }, []);

  // Keyboard navigation state
  const [showShortcutHelp, setShowShortcutHelp] = useState(false);
  const arrowNavRef = useRef<((direction: "up" | "down" | "left" | "right") => void) | null>(null);
  const cycleSectionRef = useRef<(() => void) | null>(null);
  const lastFocusedNodeRef = useRef<string | null>(null);

  const handleRegisterArrowNav = useCallback(
    (fn: (direction: "up" | "down" | "left" | "right") => void) => {
      arrowNavRef.current = fn;
    },
    [],
  );

  const handleRegisterCycleSection = useCallback(
    (fn: () => void) => {
      cycleSectionRef.current = fn;
    },
    [],
  );

  // Keyboard shortcuts are enabled in graph views and landing
  const keyboardEnabled = useMemo(
    () => view.kind === "community" || view.kind === "all" || view.kind === "search" || view.kind === "landing",
    [view.kind],
  );

  const handleEscape = useCallback(() => {
    if (showShortcutHelp) {
      setShowShortcutHelp(false);
    } else if (selectedNode) {
      lastFocusedNodeRef.current = selectedNode;
      cycleSectionRef.current = null;
      setSelectedNode(null);
    } else if (view.kind !== "landing") {
      setView({ kind: "landing" });
    }
  }, [showShortcutHelp, selectedNode, view.kind]);

  const handleSlash = useCallback(() => {
    const el = document.querySelector('input[placeholder*="Search"]') as HTMLInputElement | null;
    el?.focus();
  }, []);

  const handleQuestionMark = useCallback(() => {
    setShowShortcutHelp((prev) => !prev);
  }, []);

  const handleEnter = useCallback(() => {
    if (!selectedNode && lastFocusedNodeRef.current) {
      setSelectedNode(lastFocusedNodeRef.current);
      lastFocusedNodeRef.current = null;
    }
  }, [selectedNode]);

  const handleArrow = useCallback((direction: "up" | "down" | "left" | "right") => {
    arrowNavRef.current?.(direction);
  }, []);

  const handleTab = useCallback(() => {
    cycleSectionRef.current?.();
  }, []);

  const handleBackspace = useCallback(() => {
    if (view.kind === "community" || view.kind === "all" || view.kind === "search") {
      setView({ kind: "landing" });
      setSelectedNode(null);
      setCommunityName(null);
      setSelectedMetaCommunity(null);
    }
  }, [view.kind]);

  const handleCmdF = useCallback(() => {
    const el = document.querySelector('input[placeholder*="Search"]') as HTMLInputElement | null;
    el?.focus();
  }, []);

  useKeyboardNav({
    onEscape: handleEscape,
    onSlash: handleSlash,
    onQuestionMark: handleQuestionMark,
    onEnter: handleEnter,
    onArrow: handleArrow,
    onTab: handleTab,
    onBackspace: handleBackspace,
    onCmdF: handleCmdF,
    enabled: keyboardEnabled,
  });

  if (view.kind === "process") {
    return (
      <ProcessView
        processId={view.processId}
        processName={view.processName}
        onBack={handleProcessBack}
        onNavigateToNode={handleProcessNavigateToNode}
      />
    );
  }

  if (view.kind === "landing") {
    return (
      <div style={{ position: "relative", width: "100%", height: "100vh" }}>
        <div style={{ position: "absolute", top: "1rem", left: "1rem", zIndex: 20, display: "flex", gap: "1rem", alignItems: "center" }}>
          <SearchBar onSelectResult={(nodeId) => setView({ kind: "search", nodeId })} />
        </div>
        <CommunityMetaGraph
          onDrillDown={(communityId, name) => {
            setCommunityName(name);
            setSelectedMetaCommunity(null);
            setView({ kind: "community", communityId });
          }}
          onSelectCommunity={setSelectedMetaCommunity}
          selectedCommunityId={selectedMetaCommunity}
        />
      </div>
    );
  }

  return (
    <>
      <Breadcrumb items={breadcrumbs} onNavigate={handleBreadcrumbNavigate} />
      <GraphView
        communityId={view.kind === "community" ? view.communityId : null}
        focusNodeId={view.kind === "search" ? view.nodeId : undefined}
        onBack={() => {
          setView({ kind: "landing" });
          setCommunityName(null);
          setSelectedMetaCommunity(null);
        }}
        onSelectNode={setSelectedNode}
        onNavigateToProcess={handleNavigateToProcess}
        filters={filters}
        onFiltersChange={setFilters}
        onRegisterArrowNav={handleRegisterArrowNav}
        onRegisterCycleSection={handleRegisterCycleSection}
      />
      {showShortcutHelp && (
        <ShortcutHelp onClose={() => setShowShortcutHelp(false)} />
      )}
    </>
  );
}
