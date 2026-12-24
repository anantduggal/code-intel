import { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, Search, ArrowRight } from "lucide-react";
import { colorForLabel, getRepoColor } from "@/lib/colors";
import type { CommunitySummary, GraphNode } from "@/lib/types";
import { cn, formatCount } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

interface Props {
  communities: CommunitySummary[];
  /** What no community here holds: definitions, or the files or folders that hold them. */
  outside: GraphNode[];
  focusedId: string | null;
  onFocus: (id: string) => void;
  onDrill: (id: string, name: string) => void;
}

/** Galaxy-mode left panel: communities grouped by region, with search + sort, focus vs drill; below them what is in none. */
export function GalaxyNav({ communities, outside, focusedId, onFocus, onDrill }: Props) {
  const [q, setQ] = useState("");
  const [sort, setSort] = useState<"size" | "name">("size");
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());

  const groups = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const hit = (c: CommunitySummary) =>
      !needle ||
      c.name.toLowerCase().includes(needle) ||
      c.topSymbols.some((s) => s.toLowerCase().includes(needle)) ||
      c.region.toLowerCase().includes(needle);
    const by = new Map<string, CommunitySummary[]>();
    for (const c of communities.filter(hit)) {
      const list = by.get(c.region) ?? [];
      list.push(c);
      by.set(c.region, list);
    }
    const cmp = sort === "size" ? (a: CommunitySummary, b: CommunitySummary) => b.memberCount - a.memberCount : (a: CommunitySummary, b: CommunitySummary) => a.name.localeCompare(b.name);
    return [...by.entries()]
      .map(([region, list]) => ({ region, list: list.sort(cmp), members: list.reduce((s, c) => s + c.memberCount, 0) }))
      .sort((a, b) => (sort === "size" ? b.members - a.members : a.region.localeCompare(b.region)));
  }, [communities, q, sort]);

  const loose = useMemo(() => {
    const needle = q.trim().toLowerCase();
    const cmp = (a: GraphNode, b: GraphNode) => Number(!a.file_path) - Number(!b.file_path) || (a.file_path ?? "").localeCompare(b.file_path ?? "") || (a.start_line ?? 0) - (b.start_line ?? 0);
    return outside.filter((n) => !needle || n.name.toLowerCase().includes(needle) || n.file_path?.toLowerCase().includes(needle)).sort(cmp);
  }, [outside, q]);

  return (
    <div className="flex h-full flex-col">
      <div className="px-3 pt-3 pb-2">
        <div className="mb-2 flex items-center justify-between">
          <div className="text-[11px] font-semibold tracking-wide text-muted-foreground uppercase">{communities.length ? "Communities" : "In this project"}</div>
          <div className="flex gap-0.5 rounded-md bg-white/5 p-0.5 text-[10.5px]">
            {(["size", "name"] as const).map((s) => (
              <button key={s} onClick={() => setSort(s)} className={cn("rounded px-1.5 py-0.5", sort === s ? "bg-white/12 text-foreground" : "text-muted-foreground")}>
                {s}
              </button>
            ))}
          </div>
        </div>
        <div className="relative">
          <Search className="absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Filter by name"
            className="h-7 w-full rounded-md border bg-input pr-2 pl-7 text-xs outline-none placeholder:text-muted-foreground focus:border-white/20"
          />
        </div>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-1.5 pb-3">
          {groups.map((g) => {
            const open = !collapsed.has(g.region);
            return (
              <div key={g.region} className="mb-1">
                <button
                  className="flex w-full items-center gap-1.5 rounded-md px-1.5 py-1 text-left text-[11.5px] text-muted-foreground hover:bg-white/4"
                  onClick={() => {
                    const next = new Set(collapsed);
                    if (open) next.add(g.region);
                    else next.delete(g.region);
                    setCollapsed(next);
                  }}
                >
                  {open ? <ChevronDown className="size-3" /> : <ChevronRight className="size-3" />}
                  <span className="size-2 rounded-full" style={{ background: getRepoColor(g.region) }} />
                  <span className="min-w-0 flex-1 truncate font-medium text-foreground/85">{g.region}</span>
                  <span className="font-mono text-[10px]">{g.list.length}</span>
                </button>
                {open &&
                  g.list.map((c) => (
                    <div
                      key={c.id}
                      className={cn(
                        "group flex cursor-pointer items-center gap-2 rounded-md py-1 pr-1 pl-6 text-xs hover:bg-white/5",
                        focusedId === c.id && "bg-white/8",
                      )}
                      onClick={() => onFocus(c.id)}
                      onDoubleClick={() => onDrill(c.id, c.name)}
                      title={c.name}
                    >
                      <span className="min-w-0 flex-1 truncate">{c.name}</span>
                      <span className="font-mono text-[10px] text-muted-foreground">{formatCount(c.memberCount)}</span>
                      <button
                        className="rounded p-0.5 text-muted-foreground opacity-0 group-hover:opacity-100 hover:bg-white/10 hover:text-foreground"
                        onClick={(e) => {
                          e.stopPropagation();
                          onDrill(c.id, c.name);
                        }}
                        title="Drill in"
                      >
                        <ArrowRight className="size-3" />
                      </button>
                    </div>
                  ))}
              </div>
            );
          })}
          {loose.length > 0 && (
            <div data-testid="outside">
              {communities.length > 0 && <div className="px-1.5 pt-2 pb-1 text-[11px] font-semibold tracking-wide text-muted-foreground uppercase">In no community</div>}
              {loose.map((n) => {
                const holds = n.memberCount !== undefined;
                return (
                  <div
                    key={n.id}
                    className={cn("flex cursor-pointer items-center gap-2 rounded-md py-1 pr-1 text-xs hover:bg-white/5", holds ? "pl-1.5" : "pl-6", focusedId === n.id && "bg-white/8")}
                    onClick={() => onFocus(n.id)}
                    title={n.files ? "Open" : n.file_path}
                  >
                    <span className="size-1.5 shrink-0 rounded-full" style={{ background: colorForLabel(n.label) }} />
                    <span className="min-w-0 flex-1 truncate">{(holds && n.file_path) || n.name}</span>
                    {holds && <span className="font-mono text-[10px] text-muted-foreground">{formatCount(n.memberCount!)}</span>}
                  </div>
                );
              })}
            </div>
          )}
          {q.trim() && groups.length + loose.length === 0 && <div className="px-3 py-6 text-center text-xs text-muted-foreground">Nothing matches.</div>}
        </div>
      </ScrollArea>
    </div>
  );
}
