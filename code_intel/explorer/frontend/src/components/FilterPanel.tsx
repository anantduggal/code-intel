import { colorForLabel } from "@/lib/colors";
import { cn } from "@/lib/utils";

interface Props {
  labelCounts: [string, number][];
  edgeCounts: [string, number][];
  enabledLabels: Set<string>;
  enabledEdgeTypes: Set<string>;
  showLabels: boolean;
  onToggleLabel: (l: string) => void;
  onToggleEdgeType: (t: string) => void;
  onShowLabels: (v: boolean) => void;
}

/** Node-kind and edge-type toggle chips with counts, plus the label toggle. */
export function FilterPanel(p: Props) {
  return (
    <div className="space-y-2.5 px-3 pt-3 pb-2">
      <div>
        <div className="mb-1.5 text-[10.5px] font-semibold tracking-wide text-muted-foreground uppercase">Kinds</div>
        <div className="flex flex-wrap gap-1">
          {p.labelCounts.map(([l, n]) => (
            <Chip key={l} on={p.enabledLabels.has(l)} onClick={() => p.onToggleLabel(l)} dot={colorForLabel(l)}>
              {l} <span className="font-mono text-[10px] opacity-60">{n}</span>
            </Chip>
          ))}
        </div>
      </div>
      <div>
        <div className="mb-1.5 text-[10.5px] font-semibold tracking-wide text-muted-foreground uppercase">Edges</div>
        <div className="flex flex-wrap gap-1">
          {p.edgeCounts.map(([t, n]) => (
            <Chip key={t} on={p.enabledEdgeTypes.has(t)} onClick={() => p.onToggleEdgeType(t)}>
              {t.toLowerCase().replace(/_/g, " ")} <span className="font-mono text-[10px] opacity-60">{n}</span>
            </Chip>
          ))}
        </div>
      </div>
      <label className="flex cursor-pointer items-center gap-2 text-xs text-muted-foreground">
        <input type="checkbox" checked={p.showLabels} onChange={(e) => p.onShowLabels(e.target.checked)} className="accent-zinc-300" />
        Show labels
      </label>
    </div>
  );
}

function Chip({ on, onClick, dot, children }: { on: boolean; onClick: () => void; dot?: string; children: React.ReactNode }) {
  return (
    <button
      onClick={onClick}
      className={cn(
        "flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] transition-colors",
        on ? "border-white/15 bg-white/8 text-foreground" : "border-transparent bg-transparent text-muted-foreground/60 line-through",
      )}
    >
      {dot && <span className="size-1.5 rounded-full" style={{ background: on ? dot : "#555" }} />}
      {children}
    </button>
  );
}
