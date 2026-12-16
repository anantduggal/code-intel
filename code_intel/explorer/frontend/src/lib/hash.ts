// Hand-rolled hash routing: #/ -> galaxy; #/community/<id>?node=<nodeId> -> drilled community (+ selected node).
import type { View } from "./types";

export interface Route {
  view: View;
  nodeId: string | null;
}

export function decodeHash(hash: string): Route {
  const raw = hash.replace(/^#/, "");
  const [path, query = ""] = raw.split("?", 2);
  const params = new URLSearchParams(query);
  const nodeId = params.get("node");
  const m = path.match(/^\/community\/(.+)$/);
  if (m) {
    const communityId = decodeURIComponent(m[1]);
    return { view: { kind: "community", communityId }, nodeId };
  }
  return { view: { kind: "galaxy" }, nodeId };
}

export function encodeHash(view: View, nodeId?: string | null): string {
  const base = view.kind === "community" ? `#/community/${encodeURIComponent(view.communityId)}` : "#/";
  return nodeId ? `${base}?node=${encodeURIComponent(nodeId)}` : base;
}
