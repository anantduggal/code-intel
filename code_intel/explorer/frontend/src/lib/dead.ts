import type { CommunityDeadCount, DeadSymbol } from "./types";

/** What the dead-code overlay shows over the galaxy: the flagged ones counted by star, most first, and the others by name. */
export function deadByStar(flagged: DeadSymbol[], stars: Set<string>): { counts: CommunityDeadCount[]; others: DeadSymbol[] } {
  const counts = new Map<string, CommunityDeadCount>();
  const others: DeadSymbol[] = [];
  for (const d of flagged) {
    if (!d.communityId || !stars.has(d.communityId)) {
      others.push(d);
      continue;
    }
    const c = counts.get(d.communityId) ?? { id: d.communityId, dead: 0, possibly: 0 };
    c[d.status === "dead" ? "dead" : "possibly"] += 1;
    counts.set(c.id, c);
  }
  const all = (c: CommunityDeadCount) => c.dead + c.possibly;
  return { counts: [...counts.values()].sort((a, b) => all(b) - all(a) || a.id.localeCompare(b.id)), others };
}
