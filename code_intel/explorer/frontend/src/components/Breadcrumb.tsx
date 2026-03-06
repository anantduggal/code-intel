import type { BreadcrumbItem, NavigationLevel } from "../types";

interface BreadcrumbProps {
  items: BreadcrumbItem[];
  onNavigate: (level: NavigationLevel) => void;
}

/**
 * Breadcrumb trail for hierarchical navigation.
 * Each item except the last is clickable; the last item is bold (current level).
 */
export default function Breadcrumb({ items, onNavigate }: BreadcrumbProps) {
  if (items.length <= 1) return null;

  return (
    <div
      style={{
        position: "absolute",
        top: "1rem",
        left: "1rem",
        zIndex: 15,
        background: "var(--bg-secondary, #161b22)",
        border: "1px solid var(--border, #30363d)",
        borderRadius: "6px",
        padding: "0.4rem 0.75rem",
        fontSize: "0.8rem",
        fontFamily: "monospace",
        display: "flex",
        alignItems: "center",
        gap: "0.3rem",
        boxShadow: "0 2px 8px rgba(0, 0, 0, 0.3)",
      }}
    >
      {items.map((item, i) => {
        const isLast = i === items.length - 1;

        return (
          <span key={i} style={{ display: "flex", alignItems: "center", gap: "0.3rem" }}>
            {i > 0 && (
              <span style={{ color: "var(--text-secondary, #8b949e)" }}>&gt;</span>
            )}
            {isLast ? (
              <span style={{ color: "var(--text-primary, #e6edf3)", fontWeight: 600 }}>
                {item.label}
              </span>
            ) : (
              <span
                onClick={() => onNavigate(item.level)}
                style={{
                  color: "var(--accent, #58a6ff)",
                  cursor: "pointer",
                  textDecoration: "none",
                }}
                onMouseEnter={(e) => {
                  e.currentTarget.style.textDecoration = "underline";
                }}
                onMouseLeave={(e) => {
                  e.currentTarget.style.textDecoration = "none";
                }}
              >
                {item.label}
              </span>
            )}
          </span>
        );
      })}
    </div>
  );
}
