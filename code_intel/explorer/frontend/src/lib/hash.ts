// Hand-rolled hash routing: #/ -> galaxy; #/community/<id>?node=<nodeId> -> drilled community (+ selected node).
// The open overlay rides in the same query, so a link opens the page with it drawn:
//   changes=<ref>                 a diff's blast radius (`changes=` alone: the working tree's uncommitted changes)
//   dead                          the dead-code overlay
//   path=<id>[&to=<id>][&edges=all]  a path being picked (no `to` yet) or traced
import type { Overlay, View } from "./types";

export interface Route {
  view: View;
  nodeId: string | null;
  overlay: Overlay;
}

/** A symbol's name from its id (`<file>:<name>:<Kind>`), for a path end that arrived in a URL; a bare name is kept. */
export function nameFromId(id: string): string {
  return id.split(":").slice(-2, -1)[0] || id;
}

function decodeOverlay(params: URLSearchParams): Overlay {
  if (params.has("changes")) return { kind: "changes", ref: params.get("changes") ?? "" };
  if (params.has("dead")) return { kind: "dead" };
  const from = params.get("path");
  if (!from) return null;
  const to = params.get("to");
  return {
    kind: "path",
    source: { id: from, name: nameFromId(from) },
    target: to ? { id: to, name: nameFromId(to) } : null,
    allEdges: params.get("edges") === "all",
  };
}

export function decodeHash(hash: string): Route {
  const raw = hash.replace(/^#/, "");
  const [path, query = ""] = raw.split("?", 2);
  const params = new URLSearchParams(query);
  const nodeId = params.get("node");
  const overlay = decodeOverlay(params);
  const m = path.match(/^\/community\/(.+)$/);
  if (m) {
    const communityId = decodeURIComponent(m[1]);
    return { view: { kind: "community", communityId }, nodeId, overlay };
  }
  return { view: { kind: "galaxy" }, nodeId, overlay };
}

// `/` and `:` may stand unescaped in a fragment (RFC 3986 3.5), so refs like `origin/main...HEAD` stay readable.
// Everything that means something in a query (`&`, `=`, `+`, `#`, space) is still escaped.
const enc = (s: string) => encodeURIComponent(s).replace(/%2F/gi, "/").replace(/%3A/gi, ":");

/** The overlay's part of the query; also its identity (two overlays with the same key draw the same thing). */
export function overlayKey(overlay: Overlay): string {
  if (!overlay) return "";
  if (overlay.kind === "dead") return "dead";
  if (overlay.kind === "changes") return `changes=${enc(overlay.ref)}`;
  const parts = [`path=${enc(overlay.source.id)}`];
  if (overlay.target) parts.push(`to=${enc(overlay.target.id)}`);
  if (overlay.allEdges) parts.push("edges=all");
  return parts.join("&");
}

export function encodeHash(view: View, nodeId?: string | null, overlay: Overlay = null): string {
  const base = view.kind === "community" ? `#/community/${encodeURIComponent(view.communityId)}` : "#/";
  const query = [nodeId ? `node=${encodeURIComponent(nodeId)}` : "", overlayKey(overlay)].filter(Boolean).join("&");
  return query ? `${base}?${query}` : base;
}
