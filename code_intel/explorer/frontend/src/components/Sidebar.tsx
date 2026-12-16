import { useMemo, useState } from "react";
import { ChevronDown, ChevronRight, FileCode2, Folder, Search } from "lucide-react";
import { colorForLabel } from "@/lib/colors";
import type { GraphNode } from "@/lib/types";
import { cn } from "@/lib/utils";
import { ScrollArea } from "./ui/scroll-area";

interface TreeDir {
  name: string;
  path: string;
  dirs: Map<string, TreeDir>;
  files: Map<string, GraphNode[]>;
  ids: Set<string>;
}

function buildTree(nodes: GraphNode[]): TreeDir {
  const root: TreeDir = { name: "", path: "", dirs: new Map(), files: new Map(), ids: new Set() };
  for (const n of nodes) {
    const parts = (n.file_path || "(no file)").split("/");
    const file = parts.pop()!;
    let d = root;
    d.ids.add(n.id);
    for (const p of parts) {
      let next = d.dirs.get(p);
      if (!next) {
        next = { name: p, path: d.path ? `${d.path}/${p}` : p, dirs: new Map(), files: new Map(), ids: new Set() };
        d.dirs.set(p, next);
      }
      d = next;
      d.ids.add(n.id);
    }
    const list = d.files.get(file) ?? [];
    list.push(n);
    d.files.set(file, list);
  }
  return root;
}

/** Single-child path flattening: a/b/c shows as one row when a and b hold nothing else. */
function flatten(d: TreeDir): TreeDir {
  let cur = d;
  let name = d.name;
  while (cur.dirs.size === 1 && cur.files.size === 0) {
    const only = [...cur.dirs.values()][0];
    name = name ? `${name}/${only.name}` : only.name;
    cur = only;
  }
  return cur === d ? d : { ...cur, name };
}

interface Props {
  nodes: GraphNode[];
  selectedId: string | null;
  onSelect: (node: GraphNode) => void;
  onHighlightDir: (ids: Set<string> | null) => void;
}

/** Community-mode left panel: a file tree of the shown members plus symbol search. */
export function Sidebar({ nodes, selectedId, onSelect, onHighlightDir }: Props) {
  const [q, setQ] = useState("");
  const [open, setOpen] = useState<Set<string>>(new Set());
  const [activeDir, setActiveDir] = useState<string | null>(null);
  const tree = useMemo(() => buildTree(nodes), [nodes]);
  const matches = useMemo(() => {
    const needle = q.trim().toLowerCase();
    if (!needle) return null;
    return nodes.filter((n) => n.name.toLowerCase().includes(needle)).sort((a, b) => (b.degree ?? 0) - (a.degree ?? 0)).slice(0, 200);
  }, [nodes, q]);

  const renderDir = (raw: TreeDir, depth: number) => {
    const d = flatten(raw);
    const isOpen = open.has(d.path) || depth === 0;
    return (
      <div key={d.path || "root"}>
        {depth > 0 && (
          <div
            className={cn("flex cursor-pointer items-center gap-1 rounded-md py-0.5 pr-1 text-xs hover:bg-white/5", activeDir === d.path && "bg-white/8")}
            style={{ paddingLeft: 4 + (depth - 1) * 12 }}
            onClick={() => {
              const next = new Set(open);
              if (next.has(d.path)) next.delete(d.path);
              else next.add(d.path);
              setOpen(next);
              const same = activeDir === d.path;
              setActiveDir(same ? null : d.path);
              onHighlightDir(same ? null : d.ids);
            }}
          >
            {isOpen ? <ChevronDown className="size-3 shrink-0 text-muted-foreground" /> : <ChevronRight className="size-3 shrink-0 text-muted-foreground" />}
            <Folder className="size-3 shrink-0 text-muted-foreground" />
            <span className="min-w-0 flex-1 truncate">{d.name}</span>
            <span className="font-mono text-[10px] text-muted-foreground">{d.ids.size}</span>
          </div>
        )}
        {isOpen && (
          <>
            {[...d.dirs.values()].sort((a, b) => a.name.localeCompare(b.name)).map((c) => renderDir(c, depth + 1))}
            {[...d.files.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([file, syms]) => (
              <div key={`${d.path}/${file}`}>
                <div className="flex items-center gap-1 py-0.5 text-xs text-muted-foreground" style={{ paddingLeft: 16 + depth * 12 }}>
                  <FileCode2 className="size-3 shrink-0" />
                  <span className="truncate">{file}</span>
                </div>
                {syms.sort((a, b) => (a.start_line ?? 0) - (b.start_line ?? 0)).map((s) => (
                  <SymbolRow key={s.id} node={s} indent={30 + depth * 12} selected={s.id === selectedId} onSelect={onSelect} />
                ))}
              </div>
            ))}
          </>
        )}
      </div>
    );
  };

  return (
    <div className="flex h-full min-h-0 flex-col">
      <div className="px-3 pt-2 pb-2">
        <div className="relative">
          <Search className="absolute top-1/2 left-2 size-3.5 -translate-y-1/2 text-muted-foreground" />
          <input
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Find a symbol in view"
            className="h-7 w-full rounded-md border bg-input pr-2 pl-7 text-xs outline-none placeholder:text-muted-foreground focus:border-white/20"
          />
        </div>
      </div>
      <ScrollArea className="min-h-0 flex-1">
        <div className="px-1.5 pb-3">
          {matches
            ? matches.map((n) => <SymbolRow key={n.id} node={n} indent={6} selected={n.id === selectedId} onSelect={onSelect} showFile />)
            : renderDir(tree, 0)}
        </div>
      </ScrollArea>
    </div>
  );
}

function SymbolRow({ node, indent, selected, onSelect, showFile }: { node: GraphNode; indent: number; selected: boolean; onSelect: (n: GraphNode) => void; showFile?: boolean }) {
  return (
    <div
      className={cn("flex cursor-pointer items-center gap-1.5 rounded-md py-0.5 pr-1 text-xs hover:bg-white/5", selected && "bg-white/10")}
      style={{ paddingLeft: indent }}
      onClick={() => onSelect(node)}
      title={node.id}
    >
      <span className="size-1.5 shrink-0 rounded-full" style={{ background: colorForLabel(node.label) }} />
      <span className="min-w-0 flex-1 truncate font-mono text-[11px]">{node.name}</span>
      {showFile && <span className="max-w-24 truncate text-[10px] text-muted-foreground">{node.file_path}</span>}
      <span className="font-mono text-[10px] text-muted-foreground">{node.degree ?? ""}</span>
    </div>
  );
}
