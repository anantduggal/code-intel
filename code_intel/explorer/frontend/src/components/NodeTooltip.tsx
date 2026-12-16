import { Html } from "@react-three/drei";
import { colorForLabel } from "@/lib/colors";
import type { GraphNode } from "@/lib/types";
import { basename } from "@/lib/utils";

/** A glass tooltip anchored to the hovered node. */
export function NodeTooltip({ node }: { node: GraphNode }) {
  return (
    <Html position={[node.x, node.y, node.z]} style={{ pointerEvents: "none" }} zIndexRange={[40, 0]}>
      <div className="glass-soft animate-fade-in ml-4 -mt-3 w-max max-w-72 rounded-lg px-3 py-2 text-xs shadow-xl">
        <div className="flex items-center gap-2">
          <span className="size-2 shrink-0 rounded-full" style={{ background: node.isCommunity ? node.color : colorForLabel(node.label) }} />
          <span className="truncate font-medium text-foreground">{node.name}</span>
        </div>
        <div className="mt-1 font-mono text-[10.5px] text-muted-foreground">
          {node.isCommunity
            ? `${node.memberCount} members · ${node.region}`
            : `${node.label}${node.file_path ? ` · ${basename(node.file_path)}` : ""}${node.degree !== undefined ? ` · degree ${node.degree}` : ""}`}
        </div>
      </div>
    </Html>
  );
}
