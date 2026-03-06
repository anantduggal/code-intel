const KIND_COLORS: Record<string, string> = {
  Function: "#4da6ff",
  Class: "#c084fc",
  Method: "#34d399",
  Endpoint: "#f472b6",
  Workflow: "#fb923c",
  Activity: "#22d3ee",
  File: "#64748b",
  Folder: "#64748b",
  Constant: "#fbbf24",
  Community: "#67e8f9",
  Process: "#f87171",
  ExternalModule: "#94a3b8",
  RayServeDeployment: "#a78bfa",
};

const COMMUNITY_HUES = [210, 270, 160, 330, 30, 180, 60, 300, 120, 0, 240, 90];

export function getNodeColor(_communityId: string | undefined, kind: string): string {
  return KIND_COLORS[kind] ?? "#64748b";
}

export function getCommunityHue(communityId: string): number {
  const parts = communityId.split(":");
  const idx = parts.length >= 2 ? parseInt(parts[1], 10) : 0;
  return COMMUNITY_HUES[(isNaN(idx) ? 0 : idx) % COMMUNITY_HUES.length];
}

export function getMetaNodeColor(communityId: string): string {
  const hue = getCommunityHue(communityId);
  return `hsl(${hue}, 65%, 55%)`;
}

export function getDeadNodeColor(kind: string): string {
  const base = KIND_COLORS[kind] ?? "#64748b";
  return base + "66";
}

export const KIND_BADGES: Record<string, { label: string; color: string }> = {
  Function: { label: "fn", color: "#4da6ff" },
  Class: { label: "cls", color: "#c084fc" },
  Method: { label: "m", color: "#34d399" },
  Endpoint: { label: "ep", color: "#f472b6" },
  Workflow: { label: "wf", color: "#fb923c" },
  Activity: { label: "act", color: "#22d3ee" },
  File: { label: "file", color: "#64748b" },
  Folder: { label: "dir", color: "#64748b" },
  Constant: { label: "const", color: "#fbbf24" },
  Community: { label: "com", color: "#67e8f9" },
  Process: { label: "proc", color: "#f87171" },
  ExternalModule: { label: "ext", color: "#94a3b8" },
  RayServeDeployment: { label: "ray", color: "#a78bfa" },
};

export function getBadge(kind: string): { label: string; color: string } {
  return KIND_BADGES[kind] ?? { label: kind.slice(0, 3).toLowerCase(), color: "#64748b" };
}
