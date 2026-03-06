interface FocusOverlayProps {
  nodeName: string | null;
}

/**
 * Overlay shown when a node is focused in graph view.
 * Displays the focused node name and hints for exiting focus mode.
 */
export default function FocusOverlay({ nodeName }: FocusOverlayProps) {
  if (!nodeName) return null;

  return (
    <div
      style={{
        position: "absolute",
        bottom: "1.5rem",
        left: "50%",
        transform: "translateX(-50%)",
        zIndex: 10,
        background: "var(--bg-secondary)",
        border: "1px solid var(--border)",
        borderRadius: "20px",
        padding: "0.5rem 1.25rem",
        display: "flex",
        alignItems: "center",
        gap: "0.75rem",
        boxShadow: "0 4px 12px rgba(0, 0, 0, 0.4)",
        whiteSpace: "nowrap",
      }}
    >
      <span
        style={{
          fontWeight: 600,
          fontSize: "0.9rem",
          color: "var(--text-primary)",
        }}
      >
        {nodeName}
      </span>
      <span
        style={{
          fontSize: "0.8rem",
          color: "var(--text-secondary)",
        }}
      >
        Click background or press Esc to exit focus
      </span>
    </div>
  );
}
