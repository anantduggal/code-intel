// d3-force-3d ships no types; this covers what lib/layout.ts uses.
declare module "d3-force-3d" {
  export interface SimNode {
    index?: number;
    x?: number;
    y?: number;
    z?: number;
    vx?: number;
    vy?: number;
    vz?: number;
    fx?: number | null;
    fy?: number | null;
    fz?: number | null;
  }
  export interface SimLink<N> {
    source: N | string | number;
    target: N | string | number;
    weight?: number;
  }
  interface Force<N> {
    (alpha: number): void;
  }
  export interface Simulation<N extends SimNode> {
    tick(iterations?: number): Simulation<N>;
    stop(): Simulation<N>;
    alpha(): number;
    alpha(a: number): Simulation<N>;
    alphaDecay(d: number): Simulation<N>;
    velocityDecay(d: number): Simulation<N>;
    force(name: string, force: Force<N> | null): Simulation<N>;
    nodes(): N[];
  }
  export function forceSimulation<N extends SimNode>(nodes?: N[], numDimensions?: number): Simulation<N>;
  export interface ManyBody<N> extends Force<N> {
    strength(s: number | ((n: N) => number)): ManyBody<N>;
    theta(t: number): ManyBody<N>;
    distanceMax(d: number): ManyBody<N>;
  }
  export function forceManyBody<N extends SimNode>(): ManyBody<N>;
  export interface Center<N> extends Force<N> {
    strength(s: number): Center<N>;
  }
  export function forceCenter<N extends SimNode>(x?: number, y?: number, z?: number): Center<N>;
  export interface Collide<N> extends Force<N> {
    radius(r: number | ((n: N) => number)): Collide<N>;
    strength(s: number): Collide<N>;
  }
  export function forceCollide<N extends SimNode>(radius?: number | ((n: N) => number)): Collide<N>;
  export interface Link<N, L> extends Force<N> {
    id(f: (n: N) => string): Link<N, L>;
    distance(d: number | ((l: L) => number)): Link<N, L>;
    strength(s: number | ((l: L) => number)): Link<N, L>;
  }
  export function forceLink<N extends SimNode, L extends SimLink<N>>(links?: L[]): Link<N, L>;
}
