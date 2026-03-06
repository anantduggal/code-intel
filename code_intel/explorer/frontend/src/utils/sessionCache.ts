// Session-scoped cache for community detail data and neighbor expansions.
// Singleton instance -- lives for the browser session, cleared on page refresh.

import type { GraphNode, GraphEdge } from "../types";

interface CachedCommunityDetail {
  nodes: GraphNode[];
  edges: GraphEdge[];
  totalCount: number | null;
  hasMore: boolean;
  fetchedAt: number;
}

class SessionCache {
  private communityDetails = new Map<string, CachedCommunityDetail>();
  private neighborExpansions = new Map<string, { nodes: GraphNode[]; edges: GraphEdge[] }>();

  getCommunityDetail(communityId: string): CachedCommunityDetail | undefined {
    return this.communityDetails.get(communityId);
  }

  setCommunityDetail(communityId: string, data: { nodes: GraphNode[]; edges: GraphEdge[]; totalCount: number | null; hasMore: boolean }): void {
    this.communityDetails.set(communityId, {
      ...data,
      fetchedAt: Date.now(),
    });
  }

  getNeighborExpansion(nodeId: string): { nodes: GraphNode[]; edges: GraphEdge[] } | undefined {
    return this.neighborExpansions.get(nodeId);
  }

  setNeighborExpansion(nodeId: string, data: { nodes: GraphNode[]; edges: GraphEdge[] }): void {
    this.neighborExpansions.set(nodeId, data);
  }

  clear(): void {
    this.communityDetails.clear();
    this.neighborExpansions.clear();
  }
}

export const sessionCache = new SessionCache();
