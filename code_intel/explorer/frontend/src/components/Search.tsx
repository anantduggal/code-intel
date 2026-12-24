import { useEffect, useRef, useState } from "react";
import { find } from "@/api/rpc";
import type { Found } from "@/lib/types";

/** A name, a file or a folder, from any page. "/" or Cmd/Ctrl+K goes to it. */
export function Search({ onPick, label = "Find a function, a file or a folder" }: { onPick: (found: Found) => void; label?: string }) {
  const [text, setText] = useState("");
  const [found, setFound] = useState<Found[] | null>(null);
  const [active, setActive] = useState(0);
  const [open, setOpen] = useState(false);
  const input = useRef<HTMLInputElement>(null);

  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (!((e.key === "k" && (e.metaKey || e.ctrlKey)) || (e.key === "/" && !(e.target instanceof HTMLInputElement)))) return;
      e.preventDefault();
      input.current?.select();
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, []);

  useEffect(() => {
    let current = true;
    if (!text.trim()) return setFound(null);
    const wait = window.setTimeout(() => {
      find(text).then(
        (f) => current && (setFound(f), setActive(0)),
        () => current && setFound([]),
      );
    }, 120);
    return () => {
      current = false;
      window.clearTimeout(wait);
    };
  }, [text]);

  const pick = (f: Found) => {
    setText("");
    setOpen(false);
    input.current?.blur();
    onPick(f);
  };
  return (
    <div className="search" data-testid="search">
      <input
        ref={input}
        value={text}
        placeholder={label}
        aria-label={label}
        spellCheck={false}
        onChange={(e) => (setText(e.target.value), setOpen(true))}
        onFocus={() => setOpen(true)}
        onBlur={() => setOpen(false)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown" || e.key === "ArrowUp") {
            e.preventDefault();
            setActive((a) => Math.max(0, Math.min((found?.length ?? 1) - 1, a + (e.key === "ArrowDown" ? 1 : -1))));
          } else if (e.key === "Enter" && found?.[active]) pick(found[active]);
          else if (e.key === "Escape") input.current?.blur();
        }}
      />
      {open && found && (
        <div className="found" data-testid="search-results">
          {found.length === 0 && <p>Nothing has this name.</p>}
          {found.map((f, k) => (
            <button key={(f.at ?? f.in)!} className={k === active ? "on" : ""} onMouseDown={(e) => e.preventDefault()} onMouseEnter={() => setActive(k)} onClick={() => pick(f)}>
              <b>{f.name}</b>
              <small>{f.kind}{f.where && `, ${f.where}`}</small>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
