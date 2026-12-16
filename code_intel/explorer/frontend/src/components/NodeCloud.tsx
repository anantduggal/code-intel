import { useEffect, useLayoutEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import type { ThreeEvent } from "@react-three/fiber";
import type { GraphNode } from "@/lib/types";

interface Props {
  nodes: GraphNode[];
  highlighted: Set<string> | null;
  selectedId: string | null;
  hoveredId: string | null;
  /** Ids drawn in a warning tint (overlays such as dead code); null = none. */
  tinted?: Map<string, string> | null;
  onHover: (node: GraphNode | null) => void;
  onClick: (node: GraphNode, event: ThreeEvent<MouseEvent>) => void;
}

const BOOST_SELECTED = 2.6;
const BOOST_HIGHLIGHT = 1.9;
const BASE = 1.0;
const DIMMED = 0.16;

function capacityFor(n: number): number {
  let c = 256;
  while (c < n) c *= 2;
  return c;
}

/** Every node as one instanced sphere; colours above 1.0 are what Bloom turns into glow. */
export function NodeCloud({ nodes, highlighted, selectedId, hoveredId, tinted, onHover, onClick }: Props) {
  const ref = useRef<THREE.InstancedMesh>(null);
  const capacity = capacityFor(nodes.length);
  const geometry = useMemo(() => new THREE.SphereGeometry(1, 18, 14), []);
  const material = useMemo(() => new THREE.MeshBasicMaterial({ toneMapped: false }), []);
  useEffect(() => () => { geometry.dispose(); material.dispose(); }, [geometry, material]);

  useLayoutEffect(() => {
    const mesh = ref.current;
    if (!mesh) return;
    const m = new THREE.Matrix4();
    const q = new THREE.Quaternion();
    const s = new THREE.Vector3();
    const p = new THREE.Vector3();
    nodes.forEach((n, i) => {
      const grow = n.id === selectedId ? 1.45 : n.id === hoveredId ? 1.25 : 1;
      s.setScalar(n.size * grow);
      p.set(n.x, n.y, n.z);
      m.compose(p, q, s);
      mesh.setMatrixAt(i, m);
    });
    mesh.count = nodes.length;
    mesh.instanceMatrix.needsUpdate = true;
    mesh.computeBoundingSphere();
  }, [nodes, selectedId, hoveredId]);

  useLayoutEffect(() => {
    const mesh = ref.current;
    if (!mesh) return;
    const c = new THREE.Color();
    nodes.forEach((n, i) => {
      const tint = tinted?.get(n.id);
      c.set(tint ?? n.color);
      let k = BASE;
      if (n.id === selectedId) k = BOOST_SELECTED;
      else if (highlighted) k = highlighted.has(n.id) ? BOOST_HIGHLIGHT : DIMMED;
      else if (tinted) k = tint ? BOOST_HIGHLIGHT : DIMMED * 1.6;
      if (n.id === hoveredId) k = Math.max(k, BOOST_HIGHLIGHT);
      c.multiplyScalar(k);
      mesh.setColorAt(i, c);
    });
    if (mesh.instanceColor) mesh.instanceColor.needsUpdate = true;
  }, [nodes, highlighted, selectedId, hoveredId, tinted]);

  return (
    <instancedMesh
      key={capacity}
      ref={ref}
      args={[geometry, material, capacity]}
      frustumCulled={false}
      onPointerMove={(e) => {
        e.stopPropagation();
        const n = e.instanceId !== undefined ? nodes[e.instanceId] : undefined;
        if (n && n.id !== hoveredId) onHover(n);
      }}
      onPointerOut={() => onHover(null)}
      onClick={(e) => {
        e.stopPropagation();
        const n = e.instanceId !== undefined ? nodes[e.instanceId] : undefined;
        if (n) onClick(n, e);
      }}
    />
  );
}
