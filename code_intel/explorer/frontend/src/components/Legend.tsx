import { STELLAR_LEGEND } from "@/lib/colors";

export function Legend({ mode }: { mode: "galaxy" | "community" }) {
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
