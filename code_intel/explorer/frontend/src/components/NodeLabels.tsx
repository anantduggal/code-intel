import { useEffect, useMemo, useRef } from "react";
import * as THREE from "three";
import type { GraphNode } from "@/lib/types";

interface Props {
  nodes: GraphNode[];
  highlighted: Set<string> | null;
  selectedId: string | null;
  max?: number;
}

const FONT_PX = 44;

function makeTexture(text: string): { texture: THREE.CanvasTexture; aspect: number } {
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d")!;
  const font = `500 ${FONT_PX}px Inter, ui-sans-serif, system-ui, sans-serif`;
  ctx.font = font;
  const w = Math.ceil(ctx.measureText(text).width) + 24;
  const h = FONT_PX + 22;
  canvas.width = w;
  canvas.height = h;
  ctx.font = font;
  ctx.textBaseline = "middle";
  ctx.lineJoin = "round";
  ctx.lineWidth = 8;
  ctx.strokeStyle = "rgba(6,6,8,0.92)";
  ctx.strokeText(text, 12, h / 2);
  ctx.fillStyle = "rgba(236,236,240,0.96)";
  ctx.fillText(text, 12, h / 2);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.minFilter = THREE.LinearFilter;
  return { texture, aspect: w / h };
}

function shorten(s: string, n = 30): string {
  return s.length > n ? `${s.slice(0, n - 1)}…` : s;
}

/** Canvas-texture sprite labels for the highest-priority nodes and every `named` one, sized in world units. */
export function NodeLabels({ nodes, highlighted, selectedId, max = 80 }: Props) {
  const cache = useRef(new Map<string, { texture: THREE.CanvasTexture; aspect: number }>());
  useEffect(() => {
    const c = cache.current;
    return () => {
      c.forEach((v) => v.texture.dispose());
      c.clear();
    };
  }, []);

  const chosen = useMemo(() => {
    const score = (n: GraphNode) =>
      (n.id === selectedId ? 1e9 : 0) + (highlighted?.has(n.id) ? 1e6 : 0) + n.size * 100 + (n.degree ?? 0);
    const pool = highlighted ? nodes.filter((n) => highlighted.has(n.id) || n.id === selectedId) : nodes;
    const sorted = [...pool].sort((a, b) => score(b) - score(a));
    const top = new Set(sorted.slice(0, max));
    return sorted.filter((n) => top.has(n) || n.named);
  }, [nodes, highlighted, selectedId, max]);

  return (
    <group>
      {chosen.map((n) => {
        const text = shorten(n.name);
        let entry = cache.current.get(text);
        if (!entry) {
          entry = makeTexture(text);
          cache.current.set(text, entry);
        }
        const h = n.isCommunity ? 3.2 + n.size * 0.45 : 2.2 + n.size * 0.35;
        return (
          <sprite
            key={n.id}
            position={[n.x, n.y + n.size + h * 0.75, n.z]}
            scale={[h * entry.aspect, h, 1]}
            raycast={() => null}
            renderOrder={10}
          >
            <spriteMaterial map={entry.texture} transparent depthWrite={false} depthTest={false} toneMapped={false} />
          </sprite>
        );
      })}
    </group>
  );
}
