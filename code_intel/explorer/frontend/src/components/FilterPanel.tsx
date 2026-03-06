import type { FilterState } from "../types";
import { DEFAULT_FILTER_STATE } from "../types";

interface FilterPanelProps {
  filters: FilterState;
  onFiltersChange: (filters: FilterState) => void;
  options: {
    communities: { id: string; name: string }[];
    nodeKinds: string[];
    filePrefixes: string[];
    edgeTypes: string[];
  };
}

const selectStyle: React.CSSProperties = {
  background: "var(--bg-tertiary, #21262d)",
  color: "var(--text-primary, #e6edf3)",
  border: "1px solid var(--border, #30363d)",
  borderRadius: "4px",
  padding: "0.35rem 0.5rem",
  fontSize: "0.8rem",
  cursor: "pointer",
  minWidth: "120px",
};

const clearButtonStyle: React.CSSProperties = {
  background: "transparent",
  color: "var(--text-secondary, #8b949e)",
  border: "1px solid var(--border, #30363d)",
  borderRadius: "4px",
  padding: "0.35rem 0.75rem",
  fontSize: "0.75rem",
  cursor: "pointer",
  whiteSpace: "nowrap",
};

function activeFilterCount(filters: FilterState): number {
  let count = 0;
  if (filters.community !== null) count++;
  if (filters.nodeKind !== null) count++;
  if (filters.filePrefix !== null) count++;
  if (filters.edgeTypes.length > 0) count++;
  return count;
}

export default function FilterPanel({
  filters,
  onFiltersChange,
  options,
}: FilterPanelProps) {
  const count = activeFilterCount(filters);

  return (
    <div
      style={{
        background: "var(--bg-secondary, #161b22)",
        borderBottom: "1px solid var(--border, #30363d)",
        padding: "0.5rem 1rem",
        display: "flex",
        alignItems: "center",
        gap: "0.75rem",
        flexWrap: "wrap",
        flexShrink: 0,
      }}
    >
      {/* Community filter */}
      <select
        value={filters.community ?? ""}
        onChange={(e) =>
          onFiltersChange({
            ...filters,
            community: e.target.value || null,
          })
        }
        style={selectStyle}
      >
        <option value="">All communities</option>
        {options.communities.map((c) => (
          <option key={c.id} value={c.id}>
            {c.name}
          </option>
        ))}
      </select>

      {/* Node kind filter */}
      <select
        value={filters.nodeKind ?? ""}
        onChange={(e) =>
          onFiltersChange({
            ...filters,
            nodeKind: e.target.value || null,
          })
        }
        style={selectStyle}
      >
        <option value="">All types</option>
        {options.nodeKinds.map((kind) => (
          <option key={kind} value={kind}>
            {kind}
          </option>
        ))}
      </select>

      {/* File prefix filter */}
      <select
        value={filters.filePrefix ?? ""}
        onChange={(e) =>
          onFiltersChange({
            ...filters,
            filePrefix: e.target.value || null,
          })
        }
        style={selectStyle}
      >
        <option value="">All paths</option>
        {options.filePrefixes.map((prefix) => (
          <option key={prefix} value={prefix}>
            {prefix}
          </option>
        ))}
      </select>

      {/* Edge type filter */}
      <select
        value={filters.edgeTypes.length === 1 ? filters.edgeTypes[0] : ""}
        onChange={(e) =>
          onFiltersChange({
            ...filters,
            edgeTypes: e.target.value ? [e.target.value] : [],
          })
        }
        style={selectStyle}
      >
        <option value="">All edges</option>
        {options.edgeTypes.map((type) => (
          <option key={type} value={type}>
            {type}
          </option>
        ))}
      </select>

      {/* Active filter indicator and clear button */}
      {count > 0 && (
        <>
          <span
            style={{
              fontSize: "0.75rem",
              color: "var(--accent, #58a6ff)",
              whiteSpace: "nowrap",
            }}
          >
            {count} filter{count > 1 ? "s" : ""} active
          </span>
          <button
            onClick={() => onFiltersChange(DEFAULT_FILTER_STATE)}
            style={clearButtonStyle}
          >
            Clear filters
          </button>
        </>
      )}
    </div>
  );
}
