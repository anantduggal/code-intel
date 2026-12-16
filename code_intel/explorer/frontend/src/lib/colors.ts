// Three colour systems: node kind (dots), stellar temperature (degree), nebula (region hue).

const KIND_COLORS: Record<string, string> = {
  Function: "#7dd3fc",
  Method: "#a5b4fc",
  Class: "#fbbf24",
  Interface: "#f0abfc",
  Enum: "#f9a8d4",
  TypeAlias: "#c4b5fd",
  Constant: "#86efac",
  File: "#94a3b8",
  Folder: "#64748b",
  Component: "#5eead4",
  Hook: "#2dd4bf",
  Endpoint: "#fb7185",
  ExternalModule: "#64748b",
  Community: "#e4e4e7",
  Process: "#fdba74",
};

export function colorForLabel(kind: string): string {
  return KIND_COLORS[kind] ?? "#cbd5e1";
}

/** Hubs burn blue-white, leaves glow ember-red. */
export const STELLAR_LEGEND: { min: number; color: string; label: string }[] = [
  { min: 32, color: "#a9c4ff", label: "32+" },
  { min: 16, color: "#dbe6ff", label: "16-31" },
  { min: 8, color: "#fff4dc", label: "8-15" },
  { min: 4, color: "#ffd27a", label: "4-7" },
  { min: 2, color: "#ff9f4a", label: "2-3" },
  { min: 0, color: "#ff5f3a", label: "0-1" },
];

export function stellarColor(degree: number): string {
  for (const band of STELLAR_LEGEND) if (degree >= band.min) return band.color;
  return STELLAR_LEGEND[STELLAR_LEGEND.length - 1].color;
}

export const NEBULA_PALETTE = [
  "#8b7cf6", // violet
  "#38bdf8", // sky
  "#f472b6", // pink
  "#fbbf24", // amber
  "#34d399", // emerald
  "#fb7185", // rose
  "#60a5fa", // blue
  "#a3e635", // lime
  "#f97316", // orange
  "#2dd4bf", // teal
  "#e879f9", // fuchsia
  "#facc15", // yellow
];

export function hashString(s: string): number {
  // FNV-1a 32-bit
  let h = 0x811c9dc5;
  for (let i = 0; i < s.length; i++) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return h >>> 0;
}

export function getRepoColor(region: string): string {
  return NEBULA_PALETTE[hashString(region) % NEBULA_PALETTE.length];
}

export function lightenTowardWhite(hex: string, t: number): string {
  const n = parseInt(hex.slice(1), 16);
  const mix = (c: number) => Math.round(c + (255 - c) * Math.max(0, Math.min(1, t)));
  const r = mix((n >> 16) & 255), g = mix((n >> 8) & 255), b = mix(n & 255);
  return `#${((1 << 24) | (r << 16) | (g << 8) | b).toString(16).slice(1)}`;
}

/** Dominant directory -> region name. Two segments when the first is shared by most communities. */
export function regionsFor(dirsByCommunity: string[][]): string[] {
  const firsts = dirsByCommunity.map((d) => (d[0] ?? "").split("/")[0] || "(root)");
  const counts = new Map<string, number>();
  for (const f of firsts) counts.set(f, (counts.get(f) ?? 0) + 1);
  return dirsByCommunity.map((d, i) => {
    const first = firsts[i];
    const share = (counts.get(first) ?? 0) / Math.max(1, firsts.length);
    const parts = (d[0] ?? "").split("/").filter(Boolean);
    return share > 0.4 && parts.length > 1 ? parts.slice(0, 2).join("/") : first;
  });
}

/** Blast-radius tiers (the impact tool's own), plus the seed and what it calls. */
export const IMPACT_COLORS = {
  seed: "#ffffff",
  "WILL BREAK": "#ff4d4d",
  "LIKELY AFFECTED": "#ffa53d",
  "MAY NEED TESTING": "#ffe27a",
  callee: "#6cc4ff",
} as const;

/** Path overlay: where a traced path starts and ends, and the symbols it passes through. */
export const PATH_COLORS = {
  source: "#5ef0c0",
  target: "#ff7ad9",
  hop: "#ffe9a8",
} as const;

/** Dead-code overlay: the dead_code tool's two tiers. */
export const DEAD_COLORS = {
  dead: "#ff4d4d",
  possibly: "#ffb13d",
  alive: "#3a3a42",
} as const;

/** A star's tint by how much of it is dead: grey when none, toward red as the share grows. */
export function deadShareColor(share: number): string {
  if (share <= 0) return DEAD_COLORS.alive;
  const t = Math.min(1, Math.sqrt(share * 3));
  const from = [0x6b, 0x5a, 0x5a], to = [0xff, 0x3d, 0x3d];
  const c = from.map((f, i) => Math.round(f + (to[i] - f) * t));
  return `#${((1 << 24) | (c[0] << 16) | (c[1] << 8) | c[2]).toString(16).slice(1)}`;
}
