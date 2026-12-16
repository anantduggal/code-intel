import { useCallback, useEffect, useRef, useState } from "react";
import { ChevronLeft } from "lucide-react";
import { GraphWorkspace } from "@/components/GraphWorkspace";
import { fetchCommunities } from "@/hooks/useGraphData";
import { decodeHash, encodeHash } from "@/lib/hash";
import type { View } from "@/lib/types";

export function App() {
  const initial = useRef(decodeHash(window.location.hash));
  const [view, setView] = useState<View>(initial.current.view);
  const [nodeId, setNodeId] = useState<string | null>(initial.current.nodeId);
  const [communityName, setCommunityName] = useState<string | undefined>();
  const skipHashWrite = useRef(false);

  // state -> hash
  useEffect(() => {
    if (skipHashWrite.current) {
      skipHashWrite.current = false;
      return;
    }
    const next = encodeHash(view, nodeId);
    if (window.location.hash !== next) window.history.pushState(null, "", next);
  }, [view, nodeId]);

  // back / forward -> state
  useEffect(() => {
    const onHash = () => {
      const r = decodeHash(window.location.hash);
      skipHashWrite.current = true;
      setView(r.view);
      setNodeId(r.nodeId);
    };
    window.addEventListener("popstate", onHash);
    window.addEventListener("hashchange", onHash);
    return () => {
      window.removeEventListener("popstate", onHash);
      window.removeEventListener("hashchange", onHash);
    };
  }, []);

  // A community opened from a URL has no name yet: look it up.
  useEffect(() => {
    if (view.kind !== "community") return;
    if (view.communityName) {
      setCommunityName(view.communityName);
      return;
    }
    setCommunityName(undefined);
    fetchCommunities().then((cs) => setCommunityName(cs.find((c) => c.id === view.communityId)?.name), () => undefined);
  }, [view]);

  const handleDrill = useCallback((communityId: string, name?: string) => {
    setNodeId(null);
    setView({ kind: "community", communityId, communityName: name });
  }, []);
  const goGalaxy = useCallback(() => {
    setNodeId(null);
    setView({ kind: "galaxy" });
  }, []);

  const workspaceKey = view.kind === "community" ? view.communityId : "galaxy";

  return (
    <div className="flex h-full flex-col">
      <header className="glass-header relative z-10 flex h-12 shrink-0 items-center gap-3 px-4">
        <span className="status-dot size-2 rounded-full bg-green-300" />
        <span className="text-[13.5px] font-semibold tracking-tight">Code Intelligence</span>
        <span className="text-muted-foreground/50">/</span>
        <nav className="flex min-w-0 items-center gap-1.5 text-[13px]">
          <button className={view.kind === "galaxy" ? "text-foreground" : "text-muted-foreground hover:text-foreground"} onClick={goGalaxy}>
            All Communities
          </button>
          {view.kind === "community" && (
            <>
              <span className="text-muted-foreground/50">/</span>
              <span className="truncate text-foreground" title={communityName}>{communityName ?? view.communityId}</span>
            </>
          )}
        </nav>
        <div className="flex-1" />
        {view.kind === "community" && (
          <button className="flex items-center gap-1 rounded-md px-2 py-1 text-xs text-muted-foreground hover:bg-white/6 hover:text-foreground" onClick={goGalaxy}>
            <ChevronLeft className="size-3.5" /> Back to galaxy
          </button>
        )}
      </header>
      <main className="relative min-h-0 flex-1">
        <GraphWorkspace
          key={workspaceKey}
          view={view}
          onDrill={handleDrill}
          initialNodeId={nodeId}
          onSelectedNodeChange={setNodeId}
        />
      </main>
    </div>
  );
}
