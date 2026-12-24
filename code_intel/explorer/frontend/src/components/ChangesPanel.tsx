import { useEffect, useMemo, useState } from "react";
import { GitCompareArrows, X } from "lucide-react";
import { IMPACT_COLORS } from "@/lib/colors";
import type { ChangesResult, CommunitySummary, ImpactTier, RemovedSymbol, RemovedUse } from "@/lib/types";
import { basename, formatCount, linesOf } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

const TIERS: ImpactTier[] = ["WILL BREAK", "LIKELY AFFECTED", "MAY NEED TESTING"];
const TIER_LABEL: Record<ImpactTier, string> = { "WILL BREAK": "will break", "LIKELY AFFECTED": "likely affected", "MAY NEED TESTING": "may need testing" };
const REMOVED_USES: ["referenced_by" | "rebound" | "unclear", string][] = [
  ["referenced_by", "Removed, but still used"],
  ["rebound", "Removed, and another definition answers now"],
  ["unclear", "Unclear uses of removed names"],
];
/** Rows per list: the panel is for reading, the counts stay complete. */
const LIST_LIMIT = 100;
/** One-click refs that mean the same thing in any git repo. */
const PRESETS: [string, string][] = [["", "Uncommitted"], ["HEAD~1", "Last commit"]];

interface Props {
  mode: "galaxy" | "community";
  refText: string;
  result: ChangesResult | null;
  communityOf: Map<string, string> | null;
  communities: CommunitySummary[];
  communityId: string;
  loading: boolean;
  error: string | null;
  onRef: (ref: string) => void;
  onClose: () => void;
  onFocusCommunity: (id: string) => void;
  onSelect: (id: string) => void;
}

/** "path/file.py:name:Function" -> "name": the changed symbol an affected one is reached from. */
function symbolName(id: string): string {
  const parts = id.split(":");
  return parts.length >= 3 ? parts[parts.length - 2] : id;
}

function places(uses: RemovedUse[]): string {
  const all = uses.flatMap((u) => u.lines.map((line) => `${u.file_path}:${line}`));
  return all.slice(0, 3).join(", ") + (all.length > 3 ? ` (+${all.length - 3} more)` : "");
}

/** What the diff removed and code still names: never in the graph, so it is listed for the whole diff. */
function RemovedList({ title, removed, uses }: { title: string; removed: RemovedSymbol[]; uses: "referenced_by" | "rebound" | "unclear" }) {
  const rows = removed.filter((r) => r[uses].length > 0);
  if (rows.length === 0) return null;
  return (
    <div className="mb-2" data-testid={`removed-${uses}`}>
      <div className="px-2 py-1 text-[10px] font-semibold tracking-wide uppercase" style={{ color: IMPACT_COLORS[uses === "referenced_by" ? "WILL BREAK" : "MAY NEED TESTING"] }}>
        {title} <span className="font-mono font-normal text-muted-foreground">{rows.length}</span>
      </div>
      {rows.slice(0, LIST_LIMIT).map((r) => (
        <div key={`${r.file_path}:${r.old_line}:${r.name}`} className="px-2 py-1 text-xs">
          <div className="truncate" title={`was ${r.file_path}:${r.old_line}`}>{r.name}</div>
          <div className="font-mono text-[10.5px] break-all text-muted-foreground">{places(r[uses])}</div>
        </div>
      ))}
    </div>
  );
}

/** The changes overlay's panel: which diff, what changed, and what it may break (the diff_impact tool's tiers). */
export function ChangesPanel(props: Props) {
  const { mode, refText, result, communityOf, communities, communityId, loading, error, onRef, onClose, onFocusCommunity, onSelect } = props;
  const [draft, setDraft] = useState(refText);
  useEffect(() => setDraft(refText), [refText]);
  const byId = useMemo(() => new Map(communities.map((c) => [c.id, c])), [communities]);

  // Galaxy: communities ranked by changed symbols, then by symbols at risk. Community: only this one's symbols.
  const ranked = useMemo(() => {
    if (!result || !communityOf) return [];
    const tally = new Map<string, { changed: number; risk: number }>();
    const bump = (id: string, key: "changed" | "risk") => {
      const cid = communityOf.get(id);
      if (!cid || !byId.has(cid)) return;
      const t = tally.get(cid) ?? { changed: 0, risk: 0 };
      t[key] += 1;
      tally.set(cid, t);
    };
    result.changed.forEach((c) => bump(c.id, "changed"));
    result.affected.filter((a) => !a.changed).forEach((a) => bump(a.id, "risk"));
    return [...tally.entries()].sort((a, b) => b[1].changed - a[1].changed || b[1].risk - a[1].risk || a[0].localeCompare(b[0]));
  }, [result, communityOf, byId]);
  const here = (id: string) => mode === "galaxy" || communityOf?.get(id) === communityId;
  const changed = result?.changed.filter((c) => here(c.id)) ?? [];
  const atRisk = result?.affected.filter((a) => !a.changed && here(a.id)) ?? [];

  return (
    <div className="glass animate-fade-in flex h-full flex-col overflow-hidden rounded-xl" data-testid="changes-panel">
      <div className="border-b px-4 pt-3.5 pb-3">
        <div className="flex items-center gap-2">
          <GitCompareArrows className="size-4 text-sky-200" />
          <div className="flex-1 text-[13.5px] font-medium">Changes and their blast radius</div>
          <button className="rounded p-1 text-muted-foreground hover:bg-white/8 hover:text-foreground" onClick={onClose} title="Hide (c)">
            <X className="size-4" />
          </button>
        </div>
        <form
          className="mt-2 flex gap-1.5"
          onSubmit={(e) => {
            e.preventDefault();
            onRef(draft.trim());
          }}
        >
          <input
            className="min-w-0 flex-1 rounded-md border bg-black/30 px-2 py-1 font-mono text-[11.5px] outline-none focus:border-sky-300/50"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            placeholder="uncommitted (working tree vs HEAD)"
            spellCheck={false}
            data-testid="changes-ref"
          />
          <button className="rounded-md bg-white/8 px-2 text-[11px] hover:bg-white/14" type="submit">Diff</button>
        </form>
        <div className="mt-1.5 flex gap-1">
          {PRESETS.map(([ref, label]) => (
            <button key={label} onClick={() => onRef(ref)} className={"rounded-full px-2 py-0.5 text-[10.5px] " + (ref === refText ? "bg-sky-400/15 text-sky-100" : "bg-white/5 text-muted-foreground hover:text-foreground")}>
              {label}
            </button>
          ))}
          <span className="ml-auto self-center text-[10px] text-muted-foreground">or any ref, e.g. main...HEAD</span>
        </div>
        {result && (
          <>
            <div className="mt-2.5 text-[11px] text-muted-foreground">
              <span className="font-mono text-foreground">{formatCount(result.files.length)}</span> files ·{" "}
              <span className="font-mono text-foreground">{formatCount(result.changed_total)}</span> changed symbols
              {result.analysed < result.changed_total && <> · radius from the {result.analysed} most-called</>}
            </div>
            <div className="mt-1.5 flex flex-wrap gap-1.5 text-[10.5px]">
              {TIERS.map((t) => (
                <span key={t} className="flex items-center gap-1 rounded-full bg-white/5 px-2 py-0.5">
                  <span className="size-1.5 rounded-full" style={{ background: IMPACT_COLORS[t] }} />
                  <span className="font-mono text-foreground">{formatCount(result.counts[t])}</span> {TIER_LABEL[t]}
                </span>
              ))}
            </div>
          </>
        )}
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-2 py-2">
          {loading && <div className="px-2 py-3 text-xs text-muted-foreground">Diffing and tracing callers…</div>}
          {error && <div className="px-2 py-3 text-xs break-words text-destructive">{error}</div>}
          {result && !loading && result.notes.map((note) => (
            <div key={note} className="px-2 py-1 text-xs break-words text-muted-foreground">Note: {note}.</div>
          ))}
          {result && !loading && REMOVED_USES.map(([uses, title]) => <RemovedList key={uses} title={title} removed={result.removed} uses={uses} />)}
          {result && !loading && result.changed_total === 0 && (
            <div className="px-2 py-3 text-xs text-muted-foreground">No graph symbols changed{result.other_files ? ` (${result.other_files} other files changed)` : ""}.</div>
          )}
          {mode === "community" && result && communityOf && !loading && result.changed_total > 0 && changed.length + atRisk.length === 0 && (
            <div className="px-2 py-3 text-xs text-muted-foreground">Nothing in this community changed or is at risk. The counts above are the whole diff's.</div>
          )}
          {mode === "galaxy" && ranked.length > 0 && (
            <div className="mb-2">
              <div className="px-2 py-1 text-[10px] font-semibold tracking-wide text-muted-foreground uppercase">Communities touched</div>
              {ranked.slice(0, LIST_LIMIT).map(([cid, t]) => (
                <button key={cid} onClick={() => onFocusCommunity(cid)} className="flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-xs hover:bg-white/6" title={byId.get(cid)?.name}>
                  <span className="min-w-0 flex-1 truncate">{byId.get(cid)?.name}</span>
                  <span className="font-mono text-[10.5px]" style={{ color: IMPACT_COLORS.seed }} title="changed">{t.changed || ""}</span>
                  <span className="w-10 text-right font-mono text-[10.5px]" style={{ color: IMPACT_COLORS["WILL BREAK"] }} title="at risk">{t.risk || ""}</span>
                </button>
              ))}
            </div>
          )}
          {changed.length > 0 && (
            <div className="mb-2">
              <div className="px-2 py-1 text-[10px] font-semibold tracking-wide uppercase" style={{ color: IMPACT_COLORS.seed }}>
                Changed <span className="font-mono font-normal text-muted-foreground">{changed.length}</span>
              </div>
              {changed.slice(0, LIST_LIMIT).map((c) => (
                <button key={c.id} onClick={() => onSelect(c.id)} className="flex w-full items-center gap-2 rounded-md px-2 py-1 text-left text-xs hover:bg-white/6" title={c.id}>
                  <span className="min-w-0 flex-1 truncate font-mono text-[11.5px]">{c.name}</span>
                  <span className="max-w-28 shrink-0 truncate text-[10px] text-muted-foreground">{basename(c.file_path)}{c.start_line ? `:${c.start_line}` : ""}</span>
                </button>
              ))}
            </div>
          )}
          {TIERS.map((tier) => {
            const list = (result?.affected ?? []).filter((a) => a.tier === tier && !a.changed && here(a.id));
            if (!list.length) return null;
            return (
              <div key={tier} className="mb-2">
                <div className="px-2 py-1 text-[10px] font-semibold tracking-wide uppercase" style={{ color: IMPACT_COLORS[tier] }}>
                  {TIER_LABEL[tier]} <span className="font-mono font-normal text-muted-foreground">{list.length}</span>
                </div>
                {list.slice(0, LIST_LIMIT).map((a) => (
                  <button key={a.id} onClick={() => onSelect(a.id)} className="block w-full rounded-md px-2 py-1 text-left hover:bg-white/6" title={a.id}>
                    <div className="flex items-center gap-2 text-xs">
                      <span className="min-w-0 flex-1 truncate font-mono text-[11.5px]">{a.name}</span>
                      <span className="max-w-28 shrink-0 truncate text-[10px] text-muted-foreground">{basename(a.file_path)}{a.start_line ? `:${a.start_line}` : ""}</span>
                    </div>
                    <div className="truncate text-[10.5px] text-muted-foreground">
                      from {a.roots.map(symbolName).join(", ")}{a.root_count > a.roots.length ? ` +${a.root_count - a.roots.length}` : ""} · {a.called_at ? `at ${linesOf(a.called_at)}` : `depth ${a.depth}`}
                    </div>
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
