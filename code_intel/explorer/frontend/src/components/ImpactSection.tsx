import { useState } from "react";
import { Loader2, Radiation } from "lucide-react";
import { IMPACT_COLORS } from "@/lib/colors";
import type { ImpactResult, ImpactTier } from "@/lib/types";
import { basename, cn, formatCount, linesOf } from "@/lib/utils";

const TIERS: ImpactTier[] = ["WILL BREAK", "LIKELY AFFECTED", "MAY NEED TESTING"];
const SHOW = 12;

interface Props {
  result: ImpactResult | null;
  loading: boolean;
  error: string | null;
  active: boolean;
  onToggle: () => void;
  onNavigate: (id: string) => void;
}

/** The detail panel's blast-radius block: a toggle, the tier counts and the top symbols in each tier. */
export function ImpactSection({ result, loading, error, active, onToggle, onNavigate }: Props) {
  const [open, setOpen] = useState<Set<string>>(new Set());
  return (
    <div className="mb-2 rounded-lg border border-white/6 bg-white/[0.02] px-2 py-2" data-testid="impact">
      <button
        onClick={onToggle}
        className={cn(
          "flex w-full items-center justify-center gap-1.5 rounded-md px-2 py-1.5 text-xs font-medium transition-colors",
          active ? "bg-red-500/15 text-red-200 hover:bg-red-500/20" : "bg-white/6 text-foreground hover:bg-white/10",
        )}
        title="Highlight everything that may break if this changes (key: i)"
      >
        {loading ? <Loader2 className="size-3.5 animate-spin" /> : <Radiation className="size-3.5" />}
        {active ? "Hide blast radius" : "Show blast radius"}
        <kbd className="ml-1 rounded border border-white/10 px-1 font-mono text-[10px] text-muted-foreground">i</kbd>
      </button>
      {error && <div className="px-1 pt-2 text-[11px] text-destructive">{error}</div>}
      {active && result && (
        <div className="pt-2">
          <div className="flex flex-wrap gap-1 px-1 pb-1.5 text-[10.5px]">
            {TIERS.map((t) => (
              <span key={t} className="flex items-center gap-1 rounded-full bg-white/5 px-2 py-0.5">
                <span className="size-1.5 rounded-full" style={{ background: IMPACT_COLORS[t] }} />
                <span className="font-mono text-foreground">{formatCount(result.counts[t] ?? 0)}</span>
                <span className="text-muted-foreground">{t.toLowerCase()}</span>
              </span>
            ))}
            <span className="flex items-center gap-1 rounded-full bg-white/5 px-2 py-0.5">
              <span className="size-1.5 rounded-full" style={{ background: IMPACT_COLORS.callee }} />
              <span className="font-mono text-foreground">{result.callees.length}</span>
              <span className="text-muted-foreground">calls into</span>
            </span>
          </div>
          {result.total === 0 && (
            <div className="px-1 text-[11px] leading-relaxed text-muted-foreground">
              No dependents in the graph. Not proof of none: dynamic dispatch, string lookups and code outside this
              repo are not tracked.
            </div>
          )}
          {TIERS.map((t) => {
            const list = result.affected.filter((s) => s.tier === t);
            if (!list.length) return null;
            const shown = open.has(t) ? list : list.slice(0, SHOW);
            return (
              <div key={t} className="mt-1">
                <div className="px-1 py-0.5 text-[10px] font-semibold tracking-wide uppercase" style={{ color: IMPACT_COLORS[t] }}>
                  {t} <span className="font-mono font-normal text-muted-foreground">{result.counts[t]}</span>
                </div>
                {shown.map((s) => (
                  <button
                    key={s.id}
                    onClick={() => onNavigate(s.id)}
                    className="flex w-full items-center gap-2 rounded-md px-1 py-0.5 text-left text-[11.5px] hover:bg-white/6"
                    title={`${s.id}\ndepth ${s.depth} · via ${s.via} · confidence ${s.path_confidence.toFixed(2)}${s.called_at ? `\nat ${linesOf(s.called_at)}` : ""}`}
                  >
                    <span className="w-4 shrink-0 text-center font-mono text-[10px] text-muted-foreground">{s.depth}</span>
                    <span className="min-w-0 flex-1 truncate font-mono">{s.name}</span>
                    {s.is_test && <span className="rounded bg-white/6 px-1 text-[9.5px] text-muted-foreground">test</span>}
                    <span className="max-w-24 shrink-0 truncate text-[10px] text-muted-foreground">{basename(s.file_path)}</span>
                  </button>
                ))}
                {list.length > SHOW && !open.has(t) && (
                  <button className="px-1 text-[10.5px] text-muted-foreground hover:text-foreground" onClick={() => setOpen(new Set(open).add(t))}>
                    + {list.length - SHOW} more
                  </button>
                )}
              </div>
            );
          })}
          {result.truncated && <div className="px-1 pt-1 text-[10.5px] text-muted-foreground">Showing the top {result.affected.length} of {result.total}.</div>}
        </div>
      )}
    </div>
  );
}
