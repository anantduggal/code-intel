import { useEffect, useRef } from "react";
import * as THREE from "three";
import { Canvas, useFrame, useThree } from "@react-three/fiber";
import { OrbitControls, Stars } from "@react-three/drei";
import { Bloom, EffectComposer } from "@react-three/postprocessing";
import type { OrbitControls as OrbitControlsImpl } from "three-stdlib";
import type { GraphData, GraphNode } from "@/lib/types";
import { EdgeLines } from "./EdgeLines";
import { NodeCloud } from "./NodeCloud";
import { NodeLabels } from "./NodeLabels";
import { NodeTooltip } from "./NodeTooltip";

export interface CameraTarget {
  position: [number, number, number];
  lookAt: [number, number, number];
  /** Bumped to re-fly to the same target. */
  nonce: number;
}

let targetNonce = 0;

/** A camera that frames the given nodes (all of them when ids is empty). */
export function computeCameraTarget(nodes: GraphNode[], ids?: Set<string> | null): CameraTarget {
  const pool = ids && ids.size ? nodes.filter((n) => ids.has(n.id)) : nodes;
  if (pool.length === 0) return { position: [0, 60, 420], lookAt: [0, 0, 0], nonce: ++targetNonce };
  let cx = 0, cy = 0, cz = 0;
  for (const n of pool) { cx += n.x; cy += n.y; cz += n.z; }
  cx /= pool.length; cy /= pool.length; cz /= pool.length;
  let r = 0;
  for (const n of pool) r = Math.max(r, Math.hypot(n.x - cx, n.y - cy, n.z - cz) + n.size);
  const d = Math.max(60, r * 2.1 + 30);
  return { position: [cx, cy + d * 0.28, cz + d], lookAt: [cx, cy, cz], nonce: ++targetNonce };
}

/** Fly close to a node, far enough back to keep its neighbours in frame. */
export function computeNodeFocusTarget(node: GraphNode, neighbors: GraphNode[]): CameraTarget {
  let r = node.size * 6;
  for (const n of neighbors) r = Math.max(r, Math.hypot(n.x - node.x, n.y - node.y, n.z - node.z));
  const d = Math.min(Math.max(45, r * 1.5 + 20), 520);
  return { position: [node.x + d * 0.35, node.y + d * 0.22, node.z + d * 0.9], lookAt: [node.x, node.y, node.z], nonce: ++targetNonce };
}

const ease = (t: number) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);

function CameraAnimator({ target }: { target: CameraTarget | null }) {
  const { camera, controls } = useThree();
  const anim = useRef<{ from: THREE.Vector3; to: THREE.Vector3; lookFrom: THREE.Vector3; lookTo: THREE.Vector3; t: number } | null>(null);
  useEffect(() => {
    if (!target) return;
    const c = controls as unknown as OrbitControlsImpl | null;
    anim.current = {
      from: camera.position.clone(),
      to: new THREE.Vector3(...target.position),
      lookFrom: c ? c.target.clone() : new THREE.Vector3(),
      lookTo: new THREE.Vector3(...target.lookAt),
      t: 0,
    };
  }, [target, camera, controls]);
  useFrame((_, dt) => {
    const a = anim.current;
    if (!a) return;
    a.t = Math.min(1, a.t + dt / 1.1);
    const k = ease(a.t);
    camera.position.lerpVectors(a.from, a.to, k);
    const c = controls as unknown as OrbitControlsImpl | null;
    if (c) {
      c.target.lerpVectors(a.lookFrom, a.lookTo, k);
      c.update();
    } else camera.lookAt(a.lookTo);
    if (a.t >= 1) anim.current = null;
  });
  return null;
}

function IdleAutoRotate({ idleMs = 60_000 }: { idleMs?: number }) {
  const { controls, gl } = useThree();
  const last = useRef(performance.now());
  useEffect(() => {
    const el = gl.domElement;
    const poke = () => {
      last.current = performance.now();
      const c = controls as unknown as OrbitControlsImpl | null;
      if (c) c.autoRotate = false;
    };
    el.addEventListener("pointerdown", poke);
    el.addEventListener("wheel", poke, { passive: true });
    window.addEventListener("keydown", poke);
    return () => {
      el.removeEventListener("pointerdown", poke);
      el.removeEventListener("wheel", poke);
      window.removeEventListener("keydown", poke);
    };
  }, [controls, gl]);
  useFrame(() => {
    const c = controls as unknown as OrbitControlsImpl | null;
    if (c && !c.autoRotate && performance.now() - last.current > idleMs) {
      c.autoRotate = true;
      c.autoRotateSpeed = 0.35;
    }
  });
  return null;
}

export interface LodCallbacks {
  /** Camera came close to a community star: reveal its members around it. */
  onReveal: (communityId: string) => void;
  /** Camera moved well away: the members can be windowed out. */
  onUnload: (communityId: string) => void;
}

/** Throttled distance checks against each community star (galaxy mode only). */
function LodController({ stars, revealed, callbacks }: { stars: GraphNode[]; revealed: Set<string>; callbacks: LodCallbacks }) {
  const { camera } = useThree();
  const acc = useRef(0);
  const p = useRef(new THREE.Vector3());
  useFrame((_, dt) => {
    acc.current += dt;
    if (acc.current < 0.25) return;
    acc.current = 0;
    let best: GraphNode | null = null;
    let bestD = Infinity;
    for (const s of stars) {
      p.current.set(s.x, s.y, s.z);
      const d = camera.position.distanceTo(p.current);
      const near = s.size * 9 + 70;
      if (revealed.has(s.id) && d > near * 2.6) callbacks.onUnload(s.id);
      else if (!revealed.has(s.id) && d < near && d < bestD) {
        best = s;
        bestD = d;
      }
    }
    if (best) callbacks.onReveal(best.id);
  });
  return null;
}

interface SceneProps {
  data: GraphData;
  highlighted: Set<string> | null;
  emphasisedEdges?: Set<string> | null;
  tinted?: Map<string, string> | null;
  selectedId: string | null;
  hovered: GraphNode | null;
  showLabels: boolean;
  cameraTarget: CameraTarget | null;
  lod?: { stars: GraphNode[]; revealed: Set<string>; callbacks: LodCallbacks } | null;
  onHover: (node: GraphNode | null) => void;
  onSelect: (node: GraphNode) => void;
  onDoubleSelect: (node: GraphNode) => void;
  onBackground: () => void;
}

const DOUBLE_CLICK_MS = 280;

export function GraphScene(props: SceneProps) {
  const { data, highlighted, emphasisedEdges, tinted, selectedId, hovered, showLabels, cameraTarget, lod } = props;
  const clickRef = useRef<{ id: string; at: number; timer: number } | null>(null);
  const handlers = useRef(props);
  handlers.current = props;

  const onClick = (node: GraphNode) => {
    const now = performance.now();
    const prev = clickRef.current;
    if (prev && prev.id === node.id && now - prev.at < DOUBLE_CLICK_MS) {
      window.clearTimeout(prev.timer);
      clickRef.current = null;
      handlers.current.onDoubleSelect(node);
      return;
    }
    if (prev) window.clearTimeout(prev.timer);
    const timer = window.setTimeout(() => {
      clickRef.current = null;
      handlers.current.onSelect(node);
    }, DOUBLE_CLICK_MS);
    clickRef.current = { id: node.id, at: now, timer };
  };

  return (
    <Canvas
      camera={{ position: [0, 80, 520], fov: 55, near: 0.5, far: 20000 }}
      gl={{ antialias: true, powerPreference: "high-performance", preserveDrawingBuffer: true }}
      dpr={[1, 2]}
      onPointerMissed={() => handlers.current.onBackground()}
    >
      <color attach="background" args={["#060608"]} />
      <fog attach="fog" args={["#060608", 900, 4200]} />
      <ambientLight intensity={0.4} />
      <Stars radius={2400} depth={900} count={4500} factor={10} saturation={0} fade speed={0.25} />
      <EdgeLines nodes={data.nodes} edges={data.edges} highlighted={highlighted} emphasised={emphasisedEdges} />
      <NodeCloud
        nodes={data.nodes}
        highlighted={highlighted}
        selectedId={selectedId}
        hoveredId={hovered?.id ?? null}
        tinted={tinted}
        onHover={(n) => handlers.current.onHover(n)}
        onClick={onClick}
      />
      {showLabels && <NodeLabels nodes={data.nodes} highlighted={highlighted} selectedId={selectedId} />}
      {hovered && <NodeTooltip node={hovered} />}
      <OrbitControls makeDefault enableDamping dampingFactor={0.08} rotateSpeed={0.6} zoomSpeed={0.9} minDistance={8} maxDistance={6000} />
      <CameraAnimator target={cameraTarget} />
      <IdleAutoRotate />
      {lod && <LodController stars={lod.stars} revealed={lod.revealed} callbacks={lod.callbacks} />}
      <EffectComposer multisampling={0}>
        <Bloom mipmapBlur intensity={1.05} luminanceThreshold={0.62} luminanceSmoothing={0.25} radius={0.72} />
      </EffectComposer>
    </Canvas>
  );
}
