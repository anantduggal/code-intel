import { ArrowDown, ArrowLeftRight, Loader2, Route, X } from "lucide-react";
import { PATH_COLORS } from "@/lib/colors";
import type { Place, TracePath, TraceResult } from "@/lib/types";
import { basename, cn, linesOf } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

interface End {
  id: string;
  name: string;
}

interface Props {
  source: End;
  target: End;
  result: TraceResult | null;
  /** The path drawn: an index into result.paths, or -1 for the reverse path. */
  shown: number;
  allEdges: boolean;
  loading: boolean;
  error: string | null;
  onShow: (index: number) => void;
  onAllEdges: (all: boolean) => void;
  onSwap: () => void;
  onClose: () => void;
  onSelect: (id: string) => void;
}

/** How a step was reached, in words: the tool's edge type, or its two synthetic hops. */
function viaLabel(via: string | null, calledAt: Place[]): string {
  if (!via) return "";
  if (via === "constructs") return "constructs";
  if (via === "override") return "may dispatch to (override)";
  const verb = via === "CALLS" ? "calls" : via.toLowerCase().replace(/_/g, " ");
  return calledAt.length ? `${verb} at ${linesOf(calledAt)}` : verb;
}

function Steps({ path, onSelect }: { path: TracePath; onSelect: (id: string) => void }) {
  const last = path.steps.length - 1;
  return (
    <ol className="px-1">
      {path.steps.map((s, i) => {
        const color = i === 0 ? PATH_COLORS.source : i === last ? PATH_COLORS.target : PATH_COLORS.hop;
        return (
          <li key={`${s.id}-${i}`}>
            {i > 0 && (
              <div className="flex items-center gap-1.5 py-0.5 pl-[5px] text-[10.5px] text-muted-foreground">
                <ArrowDown className="size-3 shrink-0" />
                <span>{viaLabel(s.via, s.called_at)}</span>
                {s.edge_confidence < 1 && <span className="font-mono">· {s.edge_confidence.toFixed(2)}</span>}
              </div>
            )}
            <button
              className="flex w-full items-start gap-2 rounded-md px-1.5 py-1 text-left hover:bg-white/6"
              onClick={() => onSelect(s.id)}
              title={s.id}
            >
              <span className="mt-1 size-2 shrink-0 rounded-full" style={{ background: color, boxShadow: `0 0 6px ${color}` }} />
              <span className="min-w-0 flex-1">
                <span className="block truncate font-mono text-[11.5px] text-foreground">{s.name}</span>
                <span className="block truncate text-[10.5px] text-muted-foreground">
                  {s.kind} · {basename(s.file)}
                  {s.line ? `:${s.line}` : ""}
                  {s.is_test ? " · test" : ""}
                </span>
              </span>
            </button>
          </li>
        );
      })}
    </ol>
  );
}

/** The path overlay's panel: the trace tool's ranked paths from one symbol to another, each step clickable. */
export function TracePanel(props: Props) {
  const { source, target, result, shown, allEdges, loading, error, onShow, onAllEdges, onSwap, onClose, onSelect } = props;
  const path = result ? (shown === -1 ? result.reverse : result.paths[shown]) : null;
  const edgesText = allEdges ? "any edge" : "calls";
  return (
    <div className="glass animate-fade-in flex h-full flex-col overflow-hidden rounded-xl" data-testid="trace-panel">
      <div className="border-b px-4 pt-3.5 pb-3">
        <div className="flex items-center gap-2">
          <Route className="size-4" style={{ color: PATH_COLORS.source }} />
          <div className="flex-1 text-[13.5px] font-medium">Path</div>
          <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={onSwap} title="Trace the other way">
            <ArrowLeftRight className="size-3.5" />
          </button>
          <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={onClose} title="Hide (Esc)">
            <X className="size-4" />
          </button>
        </div>
        <div className="mt-1.5 space-y-0.5 font-mono text-[11.5px]">
          <div className="truncate">
            <span style={{ color: PATH_COLORS.source }}>from</span> {source.name}
          </div>
          <div className="truncate">
            <span style={{ color: PATH_COLORS.target }}>to</span> {target.name}
          </div>
        </div>
        <div className="mt-2 flex gap-1 text-[11px]">
          {([false, true] as const).map((all) => (
            <button
              key={String(all)}
              className={cn("rounded-full px-2 py-0.5", allEdges === all ? "bg-white/12 text-foreground" : "text-muted-foreground hover:bg-white/6")}
              onClick={() => onAllEdges(all)}
              title={all ? "Also follow imports, inheritance, type uses, renders, routes" : "Follow calls only (the trace tool's default)"}
            >
              {all ? "Any edge" : "Calls"}
            </button>
          ))}
        </div>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-3 py-2.5 text-xs">
          {loading && (
            <div className="flex items-center gap-2 py-3 text-muted-foreground">
              <Loader2 className="size-3.5 animate-spin" /> Tracing…
            </div>
          )}
          {error && <div className="py-2 text-[11.5px] break-words text-destructive">{error}</div>}
          {result && !loading && (
            <>
              {result.paths.length > 0 ? (
                <div className="mb-2 flex flex-wrap gap-1">
                  {result.paths.map((p, i) => (
                    <button
                      key={i}
                      className={cn("rounded-md px-2 py-1 text-left text-[11px]", shown === i ? "bg-white/12 text-foreground" : "bg-white/4 text-muted-foreground hover:bg-white/8")}
                      onClick={() => onShow(i)}
                      data-testid="trace-path"
                    >
                      <span className="font-mono">{p.hops}</span> hop{p.hops === 1 ? "" : "s"}
                      {p.confidence < 1 && <span className="font-mono"> · {p.confidence.toFixed(2)}</span>}
                    </button>
                  ))}
                </div>
              ) : (
                <div className="mb-2 leading-relaxed text-muted-foreground">
                  No {edgesText} path from <span className="font-mono text-foreground">{source.name}</span> to{" "}
                  <span className="font-mono text-foreground">{target.name}</span> within {result.max_hops} hops.
                  {result.reverse ? (
                    <> The other way there is one ({result.reverse.hops} hop{result.reverse.hops === 1 ? "" : "s"}), drawn below.</>
                  ) : (
                    !allEdges && <> Try “Any edge” to follow imports and type uses too.</>
                  )}
                </div>
              )}
              {path && <Steps path={path} onSelect={onSelect} />}
              <div className="mt-3 border-t border-white/6 pt-2 text-[10.5px] leading-relaxed text-muted-foreground">
                Shortest first, then by confidence (the product of the edges'). Searched {result.searched_hops} of {result.max_hops} hops
                along {result.edge_types.join(", ").toLowerCase()} in <span className="font-mono">{Math.round(result.elapsed_ms)} ms</span>.
                {result.truncated && <> A search frontier was cut, so a path may be missing.</>}
              </div>
            </>
          )}
        </div>
      </ScrollArea>
    </div>
  );
}

interface SectionProps {
  selected: End;
  /** The path being picked: its source, and its target once traced. */
  pick: { source: End; target: End | null } | null;
  onStart: () => void;
  onTo: () => void;
  onCancel: () => void;
}

/** The detail panel's path block: start a path here, or end the one being picked here (key: p). */
export function PathSection({ selected, pick, onStart, onTo, onCancel }: SectionProps) {
  const waiting = pick && !pick.target;
  const btn = "flex w-full items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-xs font-medium transition-colors";
  const key = <kbd className="ml-1 rounded border border-white/10 px-1 font-mono text-[10px] text-muted-foreground">p</kbd>;
  if (waiting && pick.source.id === selected.id) {
    return (
      <div className="mb-2 rounded-lg border border-white/6 bg-white/[0.02] px-2 py-2 text-[11px] text-muted-foreground" data-testid="path-section">
        <div className="flex items-center gap-1.5 px-1">
          <Route className="size-3.5" style={{ color: PATH_COLORS.source }} />
          <span className="flex-1">Path starts here. Select where it should end and press {key}</span>
          <button className="rounded p-0.5 hover:bg-white/8 hover:text-foreground" onClick={onCancel} title="Cancel">
            <X className="size-3.5" />
          </button>
        </div>
      </div>
    );
  }
  return (
    <div className="mb-2 rounded-lg border border-white/6 bg-white/[0.02] px-2 py-2" data-testid="path-section">
      {waiting ? (
        <button className={cn(btn, "bg-white/6 text-foreground hover:bg-white/10")} onClick={onTo} title="Trace the paths from the picked start to this symbol">
          <Route className="size-3.5" style={{ color: PATH_COLORS.target }} />
          <span className="min-w-0 truncate">Path from {pick.source.name} to here</span>
          {key}
        </button>
      ) : (
        <button className={cn(btn, "bg-white/6 text-foreground hover:bg-white/10")} onClick={onStart} title="Start a path here, then pick where it ends">
          <Route className="size-3.5" style={{ color: PATH_COLORS.source }} />
          Path from here
          {key}
        </button>
      )}
    </div>
  );
}
