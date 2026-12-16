import { useEffect, useMemo } from "react";
import * as THREE from "three";
import type { GraphEdge, GraphNode } from "@/lib/types";

interface Props {
  nodes: GraphNode[];
  edges: GraphEdge[];
  highlighted: Set<string> | null;
  /** Edges on a highlighted path/overlay, drawn brightest; keys "source|target". */
  emphasised?: Set<string> | null;
}

const MAX_SEGMENTS = 150_000;

/** All edges as one additive-blended line buffer with per-endpoint colours. */
export function EdgeLines({ nodes, edges, highlighted, emphasised }: Props) {
  const geometry = useMemo(() => {
    const byId = new Map(nodes.map((n) => [n.id, n]));
    let drawable = edges.filter((e) => byId.has(e.source) && byId.has(e.target));
    if (drawable.length > MAX_SEGMENTS) {
      const hot = (e: GraphEdge) => (highlighted && (highlighted.has(e.source) || highlighted.has(e.target)) ? 1 : 0);
      drawable = [...drawable].sort((a, b) => hot(b) - hot(a) || (b.weight ?? 1) - (a.weight ?? 1)).slice(0, MAX_SEGMENTS);
    }
    const maxW = Math.max(1, ...drawable.map((e) => e.weight ?? 1));
    const positions = new Float32Array(drawable.length * 6);
    const colors = new Float32Array(drawable.length * 6);
    const c = new THREE.Color();
    drawable.forEach((e, i) => {
      const a = byId.get(e.source)!, b = byId.get(e.target)!;
      positions.set([a.x, a.y, a.z, b.x, b.y, b.z], i * 6);
      const weightK = 0.22 + 0.55 * Math.sqrt((e.weight ?? 1) / maxW);
      let k = weightK;
      const key = `${e.source}|${e.target}`;
      if (emphasised?.has(key) || emphasised?.has(`${e.target}|${e.source}`)) k = 1.6;
      else if (highlighted) k = highlighted.has(e.source) && highlighted.has(e.target) ? 0.95 : 0.04;
      else if (emphasised) k = 0.05;
      c.set(a.color).multiplyScalar(k);
      colors.set([c.r, c.g, c.b], i * 6);
      c.set(b.color).multiplyScalar(k);
      colors.set([c.r, c.g, c.b], i * 6 + 3);
    });
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(positions, 3));
    g.setAttribute("color", new THREE.BufferAttribute(colors, 3));
    return g;
  }, [nodes, edges, highlighted, emphasised]);
  useEffect(() => () => geometry.dispose(), [geometry]);

  return (
    <lineSegments geometry={geometry} raycast={() => null}>
      <lineBasicMaterial
        vertexColors
        transparent
        opacity={0.6}
        blending={THREE.AdditiveBlending}
        depthWrite={false}
        toneMapped={false}
      />
    </lineSegments>
  );
}
