import { useEffect, useMemo, useState } from "react";
import { ArrowDownLeft, ArrowUpRight, Copy, Orbit, X } from "lucide-react";
import { fetchNodeConnections, fetchNodeInfo } from "@/hooks/useGraphData";
import { colorForLabel } from "@/lib/colors";
import type { NodeConnection, NodeInfo } from "@/lib/types";
import { basename, cn, linesOf } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

interface Props {
  nodeId: string;
  onClose: () => void;
  onNavigate: (c: NodeConnection) => void;
  onOpenCommunity?: (id: string, name: string) => void;
  /** Called once the connections are known (the workspace uses them to highlight). */
  onConnections?: (c: NodeConnection[]) => void;
  /** The blast-radius block (rendered above the connections). */
  impact?: React.ReactNode;
}

/** How a (direction, edge type) group reads to a person. */
const GROUP_NAMES: Record<string, string> = {
  "in:CALLS": "Callers",
  "out:CALLS": "Callees",
  "in:IMPORTS": "Imported by",
  "out:IMPORTS": "Imports",
  "in:USES_TYPE": "Used as a type by",
  "out:USES_TYPE": "Uses types",
  "in:EXTENDS": "Subclasses",
  "out:EXTENDS": "Extends",
  "in:IMPLEMENTS": "Implemented by",
  "out:IMPLEMENTS": "Implements",
  "in:DEFINES": "Defined in",
  "out:DEFINES": "Defines",
  "in:CONTAINS": "Contained in",
  "out:CONTAINS": "Contains",
  "in:STEP_IN_PROCESS": "Steps",
  "out:STEP_IN_PROCESS": "Step in process",
  "in:COUPLED_WITH": "Co-changes with",
  "out:COUPLED_WITH": "Co-changes with",
  "in:RENDERS": "Rendered by",
  "out:RENDERS": "Renders",
};
const ORDER = ["in:CALLS", "out:CALLS", "in:EXTENDS", "out:EXTENDS", "in:IMPLEMENTS", "out:IMPLEMENTS", "in:USES_TYPE", "out:USES_TYPE", "in:IMPORTS", "out:IMPORTS"];

export function NodeDetailPanel({ nodeId, onClose, onNavigate, onOpenCommunity, onConnections, impact }: Props) {
  const [info, setInfo] = useState<NodeInfo | null>(null);
  const [conns, setConns] = useState<NodeConnection[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setInfo(null);
    setConns(null);
    setError(null);
    Promise.all([fetchNodeInfo(nodeId), fetchNodeConnections(nodeId)]).then(
      ([i, c]) => {
        if (cancelled) return;
        setInfo(i);
        setConns(c);
        onConnections?.(c);
      },
      (e: unknown) => !cancelled && setError(e instanceof Error ? e.message : String(e)),
    );
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [nodeId]);

  const groups = useMemo(() => {
    const by = new Map<string, NodeConnection[]>();
    for (const c of conns ?? []) {
      const k = `${c.direction}:${c.type}`;
      const list = by.get(k) ?? [];
      list.push(c);
      by.set(k, list);
    }
    const rank = (k: string) => (ORDER.indexOf(k) === -1 ? 99 : ORDER.indexOf(k));
    return [...by.entries()].sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b));
  }, [conns]);

  const dead = info?.metadata?.dead_status as string | undefined;
  const callers = conns?.filter((c) => c.direction === "in" && c.type === "CALLS").length ?? 0;
  const callees = conns?.filter((c) => c.direction === "out" && c.type === "CALLS").length ?? 0;

  return (
    <div className="glass animate-fade-in flex h-full flex-col overflow-hidden rounded-xl" data-testid="node-detail">
      <div className="border-b px-4 pt-3.5 pb-3">
        <div className="flex items-start gap-2">
          <span className="mt-1.5 size-2 shrink-0 rounded-full" style={{ background: colorForLabel(info?.kind ?? "") }} />
          <div className="min-w-0 flex-1">
            <div className="truncate font-mono text-[14px] font-medium" title={info?.name}>{info?.name ?? "…"}</div>
            <div className="mt-0.5 text-[11px] text-muted-foreground">
              {info?.kind}
              {info?.file_path && (
                <>
                  {" · "}
                  <span className="font-mono" title={info.file_path}>
                    {basename(info.file_path)}
                    {info.start_line ? `:${info.start_line}` : ""}
                  </span>
                </>
              )}
            </div>
          </div>
          <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={onClose} title="Close (Esc)">
            <X className="size-4" />
          </button>
        </div>
        {info && (
          <div className="mt-2.5 flex flex-wrap items-center gap-1.5 text-[10.5px]">
            <Stat label="callers" value={callers} />
            <Stat label="callees" value={callees} />
            {dead && dead !== "alive" && (
              <span className={cn("rounded-full px-2 py-0.5", dead === "dead" ? "bg-red-500/15 text-red-300" : "bg-amber-500/15 text-amber-300")}>
                {dead === "dead" ? "dead code" : dead}
              </span>
            )}
            {info.communityId && onOpenCommunity && (
              <button
                className="flex items-center gap-1 rounded-full bg-white/6 px-2 py-0.5 text-muted-foreground hover:bg-white/10 hover:text-foreground"
                onClick={() => onOpenCommunity(info.communityId!, info.communityName ?? "")}
                title={info.communityName ?? ""}
              >
                <Orbit className="size-3" />
                <span className="max-w-40 truncate">{info.communityName}</span>
              </button>
            )}
            <button
              className="ml-auto rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground"
              onClick={() => navigator.clipboard?.writeText(info.id)}
              title="Copy symbol id"
            >
              <Copy className="size-3" />
            </button>
          </div>
        )}
        {info?.docstring && <div className="mt-2 line-clamp-3 text-[11.5px] leading-relaxed text-muted-foreground">{info.docstring}</div>}
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-2 py-2">
          {impact}
          {error && <div className="px-2 py-4 text-xs text-destructive">{error}</div>}
          {!conns && !error && <div className="px-2 py-4 text-xs text-muted-foreground">Loading connections…</div>}
          {conns && conns.length === 0 && <div className="px-2 py-4 text-xs text-muted-foreground">No connections in the graph.</div>}
          {groups.map(([k, list]) => (
            <div key={k} className="mb-2">
              <div className="flex items-center gap-1.5 px-2 py-1 text-[10.5px] font-semibold tracking-wide text-muted-foreground uppercase">
                {k.startsWith("in:") ? <ArrowDownLeft className="size-3" /> : <ArrowUpRight className="size-3" />}
                {GROUP_NAMES[k] ?? `${k.startsWith("in:") ? "in" : "out"} ${k.split(":")[1].toLowerCase()}`}
                <span className="font-mono font-normal">{list.length}</span>
              </div>
              {list.map((c) => (
                <button
                  key={`${k}:${c.id}`}
                  className="flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-xs hover:bg-white/6"
                  onClick={() => onNavigate(c)}
                  title={c.id}
                >
                  <span className="size-1.5 shrink-0 rounded-full" style={{ background: colorForLabel(c.kind) }} />
                  <span className="min-w-0 flex-1">
                    <span className="block truncate font-mono text-[11.5px]">{c.name}</span>
                    {linesOf(c.called_at) && <span className="block truncate text-[10px] text-muted-foreground">at {linesOf(c.called_at)}</span>}
                  </span>
                  <span className="max-w-28 shrink-0 truncate text-[10px] text-muted-foreground">{basename(c.file_path)}</span>
                </button>
              ))}
            </div>
          ))}
        </div>
      </ScrollArea>
    </div>
  );
}

function Stat({ label, value }: { label: string; value: number }) {
  return (
    <span className="rounded-full bg-white/6 px-2 py-0.5 text-muted-foreground">
      <span className="font-mono text-foreground">{value}</span> {label}
    </span>
  );
}
