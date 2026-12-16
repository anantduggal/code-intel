import { DEAD_COLORS, IMPACT_COLORS, PATH_COLORS, STELLAR_LEGEND } from "@/lib/colors";

export function Legend({ mode, overlay }: { mode: "galaxy" | "community"; overlay?: "impact" | "path" | "changes" | "dead" | null }) {
  if (overlay === "path") {
    const dot = (c: string) => ({ background: c, boxShadow: `0 0 6px ${c}` });
    return (
      <div className="glass-soft pointer-events-auto flex items-center gap-4 rounded-full px-4 py-1.5 text-[11px] text-muted-foreground">
        <span>path</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(PATH_COLORS.source)} />from</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(PATH_COLORS.hop)} />through</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(PATH_COLORS.target)} />to</span>
        {mode === "galaxy" && <span>· stars it crosses light up</span>}
      </div>
    );
  }
  if (overlay === "changes") {
    const dot = (c: string) => ({ background: c, boxShadow: `0 0 6px ${c}` });
    return (
      <div className="glass-soft pointer-events-auto flex items-center gap-4 rounded-full px-4 py-1.5 text-[11px] text-muted-foreground">
        <span>changes</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(IMPACT_COLORS.seed)} />changed</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(IMPACT_COLORS["WILL BREAK"])} />will break</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(IMPACT_COLORS["LIKELY AFFECTED"])} />likely affected</span>
        <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={dot(IMPACT_COLORS["MAY NEED TESTING"])} />may need testing</span>
        {mode === "galaxy" && <span>· a star takes its most severe member</span>}
      </div>
    );
  }
  if (overlay === "dead") {
    return (
      <div className="glass-soft pointer-events-auto flex items-center gap-4 rounded-full px-4 py-1.5 text-[11px] text-muted-foreground">
        <span>dead code</span>
        {mode === "galaxy" ? (
          <span className="flex items-center gap-1.5">
            <span className="size-2 rounded-full" style={{ background: "#6b5a5a" }} />
            <span className="size-2 rounded-full" style={{ background: "#b04848" }} />
            <span className="size-2 rounded-full" style={{ background: DEAD_COLORS.dead, boxShadow: `0 0 6px ${DEAD_COLORS.dead}` }} />
            share of members flagged · unlit = none
          </span>
        ) : (
          <>
            <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={{ background: DEAD_COLORS.dead, boxShadow: `0 0 6px ${DEAD_COLORS.dead}` }} />confirmed dead</span>
            <span className="flex items-center gap-1"><span className="size-2 rounded-full" style={{ background: DEAD_COLORS.possibly, boxShadow: `0 0 6px ${DEAD_COLORS.possibly}` }} />possibly dead</span>
          </>
        )}
      </div>
    );
  }
  if (overlay === "impact") {
    const items: [string, string][] = [
      ["changed", IMPACT_COLORS.seed],
      ["will break", IMPACT_COLORS["WILL BREAK"]],
      ["likely affected", IMPACT_COLORS["LIKELY AFFECTED"]],
      ["may need testing", IMPACT_COLORS["MAY NEED TESTING"]],
      ["calls into", IMPACT_COLORS.callee],
    ];
    return (
      <div className="glass-soft pointer-events-auto flex items-center gap-4 rounded-full px-4 py-1.5 text-[11px] text-muted-foreground">
        <span>blast radius</span>
        {items.map(([label, color]) => (
          <span key={label} className="flex items-center gap-1">
            <span className="size-2 rounded-full" style={{ background: color, boxShadow: `0 0 6px ${color}` }} />
            {label}
          </span>
        ))}
      </div>
    );
  }
  return (
    <div className="glass-soft pointer-events-auto flex items-center gap-4 rounded-full px-4 py-1.5 text-[11px] text-muted-foreground">
      {mode === "galaxy" ? (
        <>
          <span className="flex items-center gap-1.5">
            <span className="size-1.5 rounded-full bg-white/70" />
            <span className="size-2.5 rounded-full bg-white/80" />
            <span className="size-3.5 rounded-full bg-white" />
            <span className="ml-1">star size = members</span>
          </span>
          <span>hue = region</span>
          <span>line = calls / imports between communities</span>
        </>
      ) : (
        <>
          <span>degree</span>
          {[...STELLAR_LEGEND].reverse().map((b) => (
            <span key={b.label} className="flex items-center gap-1">
              <span className="size-2 rounded-full" style={{ background: b.color, boxShadow: `0 0 6px ${b.color}` }} />
              {b.label}
            </span>
          ))}
        </>
      )}
    </div>
  );
}
