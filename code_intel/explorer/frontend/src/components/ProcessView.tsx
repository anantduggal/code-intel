import { useProcessSteps } from "../hooks/useProcessSteps";
import type { ProcessStep } from "../hooks/useProcessSteps";

interface ProcessViewProps {
  processId: string;
  processName: string;
  onBack: () => void;
  onNavigateToNode: (nodeId: string) => void;
}

function ProcessStepBox({
  step,
  isLast,
  onClick,
}: {
  step: ProcessStep;
  isLast: boolean;
  onClick: () => void;
}) {
  return (
    <div style={{ display: "flex", alignItems: "center" }}>
      {/* Step box */}
      <div
        onClick={onClick}
        style={{
          padding: "0.75rem 1rem",
          background: "var(--bg-secondary)",
          border: "1px solid var(--border)",
          borderRadius: "8px",
          minWidth: "160px",
          textAlign: "center",
          cursor: "pointer",
          transition: "background 0.15s ease",
        }}
        onMouseEnter={(e) => {
          e.currentTarget.style.background = "var(--bg-tertiary)";
        }}
        onMouseLeave={(e) => {
          e.currentTarget.style.background = "var(--bg-secondary)";
        }}
      >
        <div style={{ fontWeight: 600, fontSize: "0.85rem", marginBottom: "0.25rem" }}>
          {step.name}
        </div>
        <div
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.7rem",
            fontFamily: "monospace",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
            maxWidth: "200px",
          }}
        >
          {step.filePath}
        </div>
        <div
          style={{
            color: "var(--text-secondary)",
            fontSize: "0.65rem",
            marginTop: "0.25rem",
          }}
        >
          Step {step.order}
        </div>
      </div>

      {/* Arrow connector between boxes (not after last) */}
      {!isLast && (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            width: "40px",
            flexShrink: 0,
          }}
        >
          {/* Line */}
          <div
            style={{
              flex: 1,
              height: "2px",
              background: "var(--border)",
            }}
          />
          {/* Arrowhead (CSS triangle) */}
          <div
            style={{
              width: 0,
              height: 0,
              borderTop: "6px solid transparent",
              borderBottom: "6px solid transparent",
              borderLeft: "8px solid var(--border)",
              flexShrink: 0,
            }}
          />
        </div>
      )}
    </div>
  );
}

export default function ProcessView({
  processId,
  processName,
  onBack,
  onNavigateToNode,
}: ProcessViewProps) {
  const { steps, loading } = useProcessSteps(processId);

  return (
    <div
      style={{
        height: "100vh",
        display: "flex",
        flexDirection: "column",
        background: "var(--bg-primary)",
      }}
    >
      {/* Header */}
      <div
        style={{
          padding: "1rem",
          borderBottom: "1px solid var(--border)",
          display: "flex",
          alignItems: "center",
          gap: "1rem",
        }}
      >
        <button
          onClick={onBack}
          style={{
            background: "var(--bg-secondary)",
            color: "var(--accent)",
            border: "1px solid var(--border)",
            borderRadius: "6px",
            padding: "0.5rem 1rem",
            cursor: "pointer",
            fontSize: "0.875rem",
            fontWeight: 500,
          }}
        >
          Back to Graph
        </button>
        <h2 style={{ margin: 0, fontSize: "1.25rem", fontWeight: 600 }}>
          {processName}
        </h2>
        <span style={{ color: "var(--text-secondary)", fontSize: "0.85rem" }}>
          {loading ? "Loading..." : `${steps.length} steps`}
        </span>
      </div>

      {/* Horizontal scrollable flowchart */}
      <div
        style={{
          flex: 1,
          overflowX: "auto",
          overflowY: "hidden",
          padding: "2rem",
          display: "flex",
          alignItems: "center",
        }}
      >
        {loading && (
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: "0",
            }}
          >
            {/* Placeholder pulsing boxes */}
            {[1, 2, 3].map((i) => (
              <div key={i} style={{ display: "flex", alignItems: "center" }}>
                <div
                  style={{
                    width: "160px",
                    height: "80px",
                    background: "var(--bg-secondary)",
                    border: "1px solid var(--border)",
                    borderRadius: "8px",
                    animation: "pulse 1.5s ease-in-out infinite",
                  }}
                />
                {i < 3 && (
                  <div style={{ width: "40px", height: "2px", background: "var(--border)" }} />
                )}
              </div>
            ))}
            <style>{`
              @keyframes pulse {
                0%, 100% { opacity: 1; }
                50% { opacity: 0.5; }
              }
            `}</style>
          </div>
        )}

        {!loading && steps.length === 0 && (
          <div style={{ color: "var(--text-secondary)", fontSize: "0.9rem" }}>
            No steps found for this process.
          </div>
        )}

        {!loading && steps.length > 0 && (
          <div style={{ display: "flex", alignItems: "center", gap: 0 }}>
            {steps.map((step, i) => (
              <ProcessStepBox
                key={step.nodeId}
                step={step}
                isLast={i === steps.length - 1}
                onClick={() => onNavigateToNode(step.nodeId)}
              />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
