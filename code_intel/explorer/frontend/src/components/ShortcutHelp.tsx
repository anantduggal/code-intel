interface ShortcutHelpProps {
  onClose: () => void;
}

const SHORTCUTS = [
  { key: "/", description: "Focus search" },
  { key: "?", description: "Toggle this help" },
  { key: "Escape", description: "Close panel / Go back" },
  { key: "Enter", description: "Reopen detail panel" },
  { key: "Arrow keys", description: "Navigate to connected nodes" },
  { key: "Tab", description: "Cycle detail panel sections" },
];

export default function ShortcutHelp({ onClose }: ShortcutHelpProps) {
  return (
    <div
      onClick={onClose}
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(0, 0, 0, 0.7)",
        zIndex: 200,
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
      }}
    >
      <div
        onClick={(e) => e.stopPropagation()}
        style={{
          background: "var(--bg-secondary)",
          border: "1px solid var(--border)",
          borderRadius: "12px",
          padding: "2rem",
          maxWidth: "420px",
          width: "90%",
        }}
      >
        <h2 style={{ margin: "0 0 1.25rem", fontSize: "1.1rem", fontWeight: 600 }}>
          Keyboard Shortcuts
        </h2>

        <div style={{ display: "flex", flexDirection: "column", gap: "0.6rem" }}>
          {SHORTCUTS.map((shortcut) => (
            <div
              key={shortcut.key}
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: "1rem",
              }}
            >
              <kbd
                style={{
                  fontFamily: "monospace",
                  background: "var(--bg-tertiary)",
                  padding: "0.15rem 0.4rem",
                  borderRadius: "3px",
                  fontWeight: 500,
                  fontSize: "0.85rem",
                  border: "1px solid var(--border)",
                  minWidth: "80px",
                  textAlign: "center",
                }}
              >
                {shortcut.key}
              </kbd>
              <span style={{ fontSize: "0.85rem", color: "var(--text-secondary)", flex: 1 }}>
                {shortcut.description}
              </span>
            </div>
          ))}
        </div>

        <p
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.75rem",
            marginTop: "1.25rem",
            marginBottom: 0,
            textAlign: "center",
          }}
        >
          Click anywhere to close
        </p>
      </div>
    </div>
  );
}
