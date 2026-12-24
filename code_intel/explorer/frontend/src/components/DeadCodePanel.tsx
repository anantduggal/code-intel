import { useMemo } from "react";
import { Skull, X } from "lucide-react";
import { DEAD_COLORS } from "@/lib/colors";
import type { CommunityDeadCount, CommunitySummary, DeadSymbol } from "@/lib/types";
import { basename, formatCount } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

interface Props {
  mode: "galaxy" | "community";
  counts: CommunityDeadCount[] | null;
  communities: CommunitySummary[];
  members: DeadSymbol[] | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
  onFocusCommunity: (id: string) => void;
  onSelect: (id: string) => void;
}

/** The dead-code overlay's list: how much of it is in each star and what is in none (galaxy), or what is dead here (community). */
export function DeadCodePanel({ mode, counts, communities, members, loading, error, onClose, onFocusCommunity, onSelect }: Props) {
  const byId = useMemo(() => new Map(communities.map((c) => [c.id, c])), [communities]);
  const totals = useMemo(() => {
    const t = { dead: 0, possibly: 0 };
    for (const c of counts ?? []) {
      t.dead += c.dead;
      t.possibly += c.possibly;
    }
    for (const m of members ?? []) t[m.status === "dead" ? "dead" : "possibly"] += 1;
    return t;
  }, [counts, members]);

  return (
    <div className="glass animate-fade-in flex h-full flex-col overflow-hidden rounded-xl" data-testid="dead-panel">
      <div className="border-b px-4 pt-3.5 pb-3">
        <div className="flex items-center gap-2">
          <Skull className="size-4 text-red-300" />
          <div className="flex-1 text-[13.5px] font-medium">Dead code {mode === "galaxy" ? "across the graph" : "in this community"}</div>
          <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={onClose} title="Hide (d)">
            <X className="size-4" />
          </button>
        </div>
        <div className="mt-2 flex gap-1.5 text-[10.5px]">
          <span className="flex items-center gap-1 rounded-full bg-white/5 px-2 py-0.5">
            <span className="size-1.5 rounded-full" style={{ background: DEAD_COLORS.dead }} />
            <span className="font-mono text-foreground">{formatCount(totals.dead)}</span> confirmed dead
          </span>
          <span className="flex items-center gap-1 rounded-full bg-white/5 px-2 py-0.5">
            <span className="size-1.5 rounded-full" style={{ background: DEAD_COLORS.possibly }} />
            <span className="font-mono text-foreground">{formatCount(totals.possibly)}</span> possibly dead
          </span>
        </div>
        <div className="mt-2 text-[10.5px] leading-relaxed text-muted-foreground">
          The build's dead-code pass, as the <span className="font-mono">dead_code</span> tool reports it. Dynamic
          dispatch and string lookups are not tracked: check before you delete.
        </div>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-2 py-2">
          {loading && <div className="px-2 py-3 text-xs text-muted-foreground">Finding dead code…</div>}
          {error && <div className="px-2 py-3 text-xs text-destructive">{error}</div>}
          {mode === "galaxy" &&
            (counts ?? []).filter((c) => byId.has(c.id)).map((c) => {
              const s = byId.get(c.id)!;
              return (
                <button key={c.id} onClick={() => onFocusCommunity(c.id)} className="flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-xs hover:bg-white/6" title={s.name}>
                  <span className="min-w-0 flex-1 truncate">{s.name}</span>
                  <span className="font-mono text-[10.5px]" style={{ color: DEAD_COLORS.dead }}>{c.dead}</span>
                  <span className="font-mono text-[10.5px]" style={{ color: DEAD_COLORS.possibly }}>{c.possibly}</span>
                  <span className="w-10 text-right font-mono text-[10px] text-muted-foreground">{Math.round((100 * (c.dead + c.possibly)) / Math.max(1, s.memberCount))}%</span>
                </button>
              );
            })}
          {!loading && !error && totals.dead + totals.possibly === 0 && (
            <div className="px-2 py-3 text-xs text-muted-foreground">No dead code flagged{mode === "community" ? " in this community" : ""}.</div>
          )}
          {mode === "galaxy" && !!counts?.length && !!members?.length && (
            <div className="px-2 pt-3 pb-1 text-[10px] font-semibold tracking-wide text-muted-foreground uppercase">In no community</div>
          )}
          {!loading &&
            (["dead", "possibly"] as const).map((tier) => {
              const list = (members ?? []).filter((m) => (tier === "dead" ? m.status === "dead" : m.status !== "dead"));
              if (!list.length) return null;
              return (
                <div key={tier} className="mb-2">
                  <div className="px-2 py-1 text-[10px] font-semibold tracking-wide uppercase" style={{ color: DEAD_COLORS[tier] }}>
                    {tier === "dead" ? "Confirmed dead" : "Possibly dead"} <span className="font-mono font-normal text-muted-foreground">{list.length}</span>
                  </div>
                  {list.map((m) => (
                    <button key={m.id} onClick={() => onSelect(m.id)} className="block w-full rounded-md px-2 py-1 text-left hover:bg-white/6" title={m.id}>
                      <div className="flex items-center gap-2 text-xs">
                        <span className="min-w-0 flex-1 truncate font-mono text-[11.5px]">{m.name}</span>
                        <span className="max-w-28 shrink-0 truncate text-[10px] text-muted-foreground">{basename(m.file_path)}{m.start_line ? `:${m.start_line}` : ""}</span>
                      </div>
                      {m.reason && <div className="truncate text-[10.5px] text-muted-foreground">{m.reason}</div>}
                    </button>
                  ))}
                </div>
              );
            })}
        </div>
      </ScrollArea>
    </div>
  );
}
