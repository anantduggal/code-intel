import { useEffect, useRef, useState } from "react";
import type { SearchResult } from "../types";
import { useSearch } from "../hooks/useSearch";

/** Simple kind-to-badge mapping. */
const KIND_BADGES: Record<string, { label: string; color: string }> = {
  Function: { label: "F", color: "#58a6ff" },
  Class: { label: "C", color: "#f4a261" },
  Method: { label: "M", color: "#2a9d8f" },
  Endpoint: { label: "E", color: "#e63946" },
  Workflow: { label: "W", color: "#bc6ff1" },
  Activity: { label: "A", color: "#06d6a0" },
  File: { label: "Fi", color: "#8b949e" },
  Folder: { label: "Fo", color: "#8b949e" },
  Constant: { label: "K", color: "#ffd166" },
  Community: { label: "Co", color: "#83c5be" },
  Process: { label: "P", color: "#ff6b9d" },
};

function getBadge(kind: string) {
  return KIND_BADGES[kind] ?? { label: kind.charAt(0).toUpperCase(), color: "#8b949e" };
}

interface SearchBarProps {
  onSelectResult: (nodeId: string) => void;
}

export default function SearchBar({ onSelectResult }: SearchBarProps) {
  const { results, loading, search, deepSearch, clear } = useSearch();
  const [query, setQuery] = useState("");
  const [isOpen, setIsOpen] = useState(false);
  const [selectedIndex, setSelectedIndex] = useState(-1);
  const inputRef = useRef<HTMLInputElement>(null);
  const dropdownRef = useRef<HTMLDivElement>(null);

  // Close dropdown on outside click
  useEffect(() => {
    function handleClickOutside(e: MouseEvent) {
      if (
        dropdownRef.current &&
        !dropdownRef.current.contains(e.target as Node) &&
        inputRef.current &&
        !inputRef.current.contains(e.target as Node)
      ) {
        setIsOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, []);

  function handleInputChange(value: string) {
    setQuery(value);
    setSelectedIndex(-1);
    if (!value.trim()) {
      clear();
      setIsOpen(false);
      return;
    }
    search(value);
    setIsOpen(true);
  }

  function handleKeyDown(e: React.KeyboardEvent) {
    if (e.key === "Enter") {
      e.preventDefault();
      if (selectedIndex >= 0 && selectedIndex < results.length) {
        handleSelect(results[selectedIndex]);
      } else if (query.trim()) {
        deepSearch(query);
        setIsOpen(true);
      }
    } else if (e.key === "Escape") {
      setIsOpen(false);
      inputRef.current?.blur();
    } else if (e.key === "ArrowDown") {
      e.preventDefault();
      setSelectedIndex((prev) => Math.min(prev + 1, results.length - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setSelectedIndex((prev) => Math.max(prev - 1, -1));
    }
  }

  function handleSelect(result: SearchResult) {
    onSelectResult(result.node_id);
    setIsOpen(false);
    setQuery("");
    clear();
  }

  return (
    <div style={{ position: "relative", marginBottom: "1.5rem" }}>
      <div style={{ position: "relative" }}>
        <input
          ref={inputRef}
          type="text"
          value={query}
          onChange={(e) => handleInputChange(e.target.value)}
          onKeyDown={handleKeyDown}
          onFocus={() => {
            if (results.length > 0) setIsOpen(true);
          }}
          placeholder="Search symbols... (Enter for deep search)"
          style={{
            width: "100%",
            padding: "0.75rem 1rem",
            paddingRight: loading ? "2.5rem" : "1rem",
            background: "var(--bg-secondary)",
            color: "var(--text-primary)",
            border: "1px solid var(--border)",
            borderRadius: "8px",
            fontSize: "0.95rem",
            outline: "none",
            transition: "border-color 0.15s ease",
          }}
          onMouseEnter={(e) => {
            (e.target as HTMLInputElement).style.borderColor = "var(--accent)";
          }}
          onMouseLeave={(e) => {
            if (document.activeElement !== e.target) {
              (e.target as HTMLInputElement).style.borderColor = "var(--border)";
            }
          }}
        />
        {loading && (
          <span
            style={{
              position: "absolute",
              right: "0.75rem",
              top: "50%",
              transform: "translateY(-50%)",
              color: "var(--text-secondary)",
              fontSize: "0.8rem",
            }}
          >
            ...
          </span>
        )}
      </div>

      {isOpen && results.length > 0 && (
        <div
          ref={dropdownRef}
          style={{
            position: "absolute",
            top: "100%",
            left: 0,
            right: 0,
            marginTop: "4px",
            background: "var(--bg-secondary)",
            border: "1px solid var(--border)",
            borderRadius: "8px",
            maxHeight: "320px",
            overflowY: "auto",
            zIndex: 100,
            boxShadow: "0 8px 24px rgba(0,0,0,0.4)",
          }}
        >
          {results.map((result, idx) => (
            <ResultRow
              key={result.node_id}
              result={result}
              selected={idx === selectedIndex}
              onClick={() => handleSelect(result)}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function ResultRow({
  result,
  selected,
  onClick,
}: {
  result: SearchResult;
  selected: boolean;
  onClick: () => void;
}) {
  const badge = getBadge(result.kind);

  return (
    <div
      onClick={onClick}
      role="option"
      aria-selected={selected}
      style={{
        display: "flex",
        alignItems: "center",
        gap: "0.75rem",
        padding: "0.6rem 1rem",
        cursor: "pointer",
        background: selected ? "var(--bg-tertiary)" : "transparent",
        borderBottom: "1px solid var(--border)",
        transition: "background 0.1s ease",
      }}
      onMouseEnter={(e) => {
        (e.currentTarget as HTMLElement).style.background = "var(--bg-tertiary)";
      }}
      onMouseLeave={(e) => {
        if (!selected) {
          (e.currentTarget as HTMLElement).style.background = "transparent";
        }
      }}
    >
      {/* Kind badge */}
      <span
        style={{
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          width: "24px",
          height: "24px",
          borderRadius: "4px",
          background: badge.color + "22",
          color: badge.color,
          fontSize: "0.7rem",
          fontWeight: 600,
          flexShrink: 0,
        }}
      >
        {badge.label}
      </span>

      {/* Name + file path */}
      <div style={{ minWidth: 0, flex: 1 }}>
        <div style={{ fontWeight: 500, fontSize: "0.9rem", whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
          {result.name}
        </div>
        <div
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.75rem",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {result.file_path}
        </div>
      </div>

      {/* Score */}
      <span
        style={{
          color: "var(--text-secondary)",
          fontSize: "0.7rem",
          flexShrink: 0,
        }}
      >
        {(result.score * 100).toFixed(0)}%
      </span>
    </div>
  );
}
