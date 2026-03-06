import { useEffect, useRef } from "react";
import type { View, FilterState } from "../types";

// ---------------------------------------------------------------------------
// Hash encoding/decoding
// ---------------------------------------------------------------------------

/**
 * Encode app state into a URL hash string.
 * Format: #/view-path?query-params
 */
function encodeHash(
  view: View,
  filters: FilterState,
  selectedNode: string | null,
): string {
  let path: string;
  switch (view.kind) {
    case "landing":
      path = "/";
      break;
    case "community":
      path = `/community/${view.communityId}`;
      break;
    case "all":
      path = "/all";
      break;
    case "search":
      path = `/search/${view.nodeId}`;
      break;
    case "process":
      path = `/process/${view.processId}`;
      break;
  }

  const params = new URLSearchParams();
  if (selectedNode) params.set("node", selectedNode);
  if (filters.community) params.set("community", filters.community);
  if (filters.nodeKind) params.set("kind", filters.nodeKind);
  if (filters.filePrefix) params.set("prefix", filters.filePrefix);

  const query = params.toString();
  return query ? `#${path}?${query}` : `#${path}`;
}

/**
 * Decode a URL hash into app state.
 * Returns null if the hash is empty or cannot be parsed.
 */
export function decodeHash(
  hash: string,
): { view: View; filters: Partial<FilterState>; selectedNode: string | null } | null {
  if (!hash || hash === "#" || hash === "#/") return null;

  // Strip leading #
  const raw = hash.startsWith("#") ? hash.slice(1) : hash;

  // Split path and query
  const [pathPart, queryPart] = raw.split("?");
  const params = new URLSearchParams(queryPart ?? "");

  // Parse view from path
  let view: View;
  if (pathPart === "/" || pathPart === "") {
    view = { kind: "landing" };
  } else if (pathPart.startsWith("/community/")) {
    const communityId = pathPart.slice("/community/".length);
    if (!communityId) return null;
    view = { kind: "community", communityId };
  } else if (pathPart === "/all") {
    view = { kind: "all" };
  } else if (pathPart.startsWith("/search/")) {
    const nodeId = pathPart.slice("/search/".length);
    if (!nodeId) return null;
    view = { kind: "search", nodeId };
  } else if (pathPart.startsWith("/process/")) {
    const processId = pathPart.slice("/process/".length);
    if (!processId) return null;
    view = { kind: "process", processId, processName: "" };
  } else {
    return null;
  }

  // Parse filters from query params
  const filters: Partial<FilterState> = {};
  if (params.has("community")) filters.community = params.get("community");
  if (params.has("kind")) filters.nodeKind = params.get("kind");
  if (params.has("prefix")) filters.filePrefix = params.get("prefix");

  const selectedNode = params.get("node") ?? null;

  return { view, filters, selectedNode };
}

// ---------------------------------------------------------------------------
// Hook
// ---------------------------------------------------------------------------

/**
 * Synchronize app state with the URL hash.
 *
 * - Updates the hash when view/filters/selectedNode change.
 * - Calls `onRestore` when the hash changes (back/forward navigation or initial load).
 * - Uses a `skipRef` guard to prevent infinite loops from programmatic hash changes.
 */
export function useUrlState(
  view: View,
  filters: FilterState,
  selectedNode: string | null,
  onRestore: (decoded: {
    view: View;
    filters: Partial<FilterState>;
    selectedNode: string | null;
  }) => void,
): void {
  const skipRef = useRef(false);
  const initializedRef = useRef(false);

  // On mount: restore state from existing hash (if any)
  useEffect(() => {
    if (initializedRef.current) return;
    initializedRef.current = true;

    const decoded = decodeHash(window.location.hash);
    if (decoded) {
      skipRef.current = true;
      onRestore(decoded);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Update hash when state changes
  useEffect(() => {
    const newHash = encodeHash(view, filters, selectedNode);
    if (window.location.hash !== newHash) {
      skipRef.current = true;
      window.location.hash = newHash;
    }
  }, [view, filters, selectedNode]);

  // Listen for back/forward navigation
  useEffect(() => {
    function handleHashChange() {
      if (skipRef.current) {
        skipRef.current = false;
        return;
      }
      const decoded = decodeHash(window.location.hash);
      if (decoded) {
        onRestore(decoded);
      }
    }

    window.addEventListener("hashchange", handleHashChange);
    return () => window.removeEventListener("hashchange", handleHashChange);
  }, [onRestore]);
}
