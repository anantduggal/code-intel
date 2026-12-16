import { useEffect, useRef, useState } from "react";
import { Loader2, Orbit, Search } from "lucide-react";
import { searchSymbols } from "@/hooks/useGraphData";
import { colorForLabel } from "@/lib/colors";
import type { SearchHit } from "@/lib/types";
import { basename, cn } from "@/lib/utils";

const DEBOUNCE_MS = 120;

/** Header search: resolve a name to a symbol (or community) and jump to it. "/" or Cmd/Ctrl+K focuses it. */
export function SearchBox({ onPick }: { onPick: (hit: SearchHit) => void }) {
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const seq = useRef(0);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const typing = e.target instanceof HTMLInputElement || e.target instanceof HTMLTextAreaElement;
      if ((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !typing)) {
        e.preventDefault();
        input.current?.focus();
        input.current?.select();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  useEffect(() => {
    const text = q.trim();
    if (!text) {
      setHits([]);
      setBusy(false);
      return;
    }
    const mine = ++seq.current;
    setBusy(true);
    const t = window.setTimeout(() => {
      searchSymbols(text).then(
        (h) => {
          if (mine !== seq.current) return;
          setHits(h);
          setActive(0);
          setError(null);
          setBusy(false);
        },
        (e: unknown) => {
          if (mine !== seq.current) return;
          setHits([]);
          setError(e instanceof Error ? e.message : String(e));
          setBusy(false);
        },
      );
    }, DEBOUNCE_MS);
    return () => window.clearTimeout(t);
  }, [q]);

  const pick = (h: SearchHit) => {
    onPick(h);
    setOpen(false);
    input.current?.blur();
  };

  return (
    <div className="relative w-[440px] max-w-[40vw]" data-testid="search">
      <Search className="absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
      <input
        ref={input}
        value={q}
        onChange={(e) => {
          setQ(e.target.value);
          setOpen(true);
        }}
        onFocus={() => setOpen(true)}
        onBlur={() => window.setTimeout(() => setOpen(false), 150)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown") {
            e.preventDefault();
            setActive((a) => Math.min(hits.length - 1, a + 1));
          } else if (e.key === "ArrowUp") {
            e.preventDefault();
            setActive((a) => Math.max(0, a - 1));
          } else if (e.key === "Enter" && hits[active]) {
            pick(hits[active]);
          } else if (e.key === "Escape") {
            setOpen(false);
            input.current?.blur();
          }
        }}
        placeholder="Search symbols, files, communities…"
        className="h-8 w-full rounded-lg border bg-white/[0.04] pr-14 pl-8 text-[13px] outline-none placeholder:text-muted-foreground focus:border-white/20 focus:bg-white/[0.06]"
      />
      <span className="absolute top-1/2 right-2 -translate-y-1/2 text-[10.5px] text-muted-foreground">
        {busy ? <Loader2 className="size-3.5 animate-spin" /> : <kbd className="rounded border px-1 font-mono">/</kbd>}
      </span>
      {open && q.trim() && (
        <div className="glass animate-fade-in absolute top-10 right-0 left-0 z-50 overflow-hidden rounded-xl py-1" data-testid="search-results">
          {error && <div className="px-3 py-2 text-xs text-destructive">{error}</div>}
          {!error && !busy && hits.length === 0 && <div className="px-3 py-2 text-xs text-muted-foreground">No matches.</div>}
          {hits.map((h, i) => (
            <button
              key={h.id}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => pick(h)}
              onMouseEnter={() => setActive(i)}
              className={cn("flex w-full items-center gap-2.5 px-3 py-1.5 text-left", i === active && "bg-white/8")}
              title={h.id}
            >
              {h.kind === "Community" ? (
                <Orbit className="size-3.5 shrink-0 text-muted-foreground" />
              ) : (
                <span className="size-2 shrink-0 rounded-full" style={{ background: colorForLabel(h.kind) }} />
              )}
              <span className="min-w-0 flex-1">
                <span className="block truncate font-mono text-[12.5px]">{h.name}</span>
                <span className="block truncate text-[10.5px] text-muted-foreground">
                  {h.kind}
                  {h.file_path ? ` · ${basename(h.file_path)}${h.start_line ? `:${h.start_line}` : ""}` : ""}
                </span>
              </span>
              {h.communityName && h.kind !== "Community" && (
                <span className="max-w-36 shrink-0 truncate rounded-full bg-white/6 px-2 py-0.5 text-[10px] text-muted-foreground">{h.communityName}</span>
              )}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
