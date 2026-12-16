// Replay the explorer's own data layer (src/hooks/useGraphData.ts) against the real `create_serve_app` and print
// what each step of a visit costs: galaxy, bloom, drill, streamed pages, node detail, blast radius, search and
// dead code. No browser and no socket: the app runs behind serve_pipe.py, and fetch() is routed to it. The
// latencies in docs/explorer.md and decision 0014 come from this script.
//
// usage (in code_intel/explorer/frontend, after npm ci):
//   npm run replay -- <graph.db> [--community <id>] [--impact <symbol id>] [--search a,b,c] [--ref <git ref>]
// --ref also times the changes overlay for that diff ("" = uncommitted work); the repo is the graph's own.
// --trace <from id>,<to id> times "show path A→B" (calls, then any edge) and the step placing it in communities.
// The Python side runs as `uv run python`; set CODE_INTEL_PYTHON to use another interpreter.
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";

const here = path.dirname(fileURLToPath(import.meta.url));
const frontend = path.resolve(here, "..");
const repo = path.resolve(frontend, "../../..");

const argv = process.argv.slice(2);
const flag = (name) => {
  const i = argv.indexOf(`--${name}`);
  return i >= 0 ? argv[i + 1] : undefined;
};
const db = argv.find((a, i) => !a.startsWith("--") && !argv[i - 1]?.startsWith("--"));
if (!db) {
  console.error("usage: npm run replay -- <graph.db> [--community <id>] [--impact <symbol id>] [--search a,b,c] [--ref <git ref>] [--trace <from>,<to>]");
  process.exit(2);
}

// 1. The page's data layer, bundled for node exactly as the page imports it.
const bundle = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "explorer-replay-")), "data.mjs");
await build({
  entryPoints: [path.join(frontend, "src/hooks/useGraphData.ts")],
  bundle: true,
  platform: "node",
  format: "esm",
  outfile: bundle,
  alias: { "@": path.join(frontend, "src") },
  logLevel: "warning",
});

// 2. The real app behind a pipe.
const [cmd, ...pre] = process.env.CODE_INTEL_PYTHON ? [process.env.CODE_INTEL_PYTHON] : ["uv", "run", "--project", repo, "python"];
const child = spawn(cmd, [...pre, path.join(here, "serve_pipe.py"), path.resolve(db)], {
  cwd: repo,
  stdio: ["pipe", "pipe", process.env.REPLAY_LOG ? "inherit" : "ignore"],
});
const waiting = new Map();
let ready;
const isReady = new Promise((r) => (ready = r));
createInterface({ input: child.stdout }).on("line", (line) => {
  const msg = JSON.parse(line);
  if (msg.ready) return ready();
  waiting.get(msg.id)?.(msg);
  waiting.delete(msg.id);
});
let stopping = false;
child.on("exit", (code) => {
  if (code && !stopping) console.error(`serve_pipe.py exited with ${code} (REPLAY_LOG=1 shows its output)`);
});
await isReady;
let nextId = 1;
let rpc = 0;
globalThis.fetch = (url, init) =>
  new Promise((resolve) => {
    rpc++;
    const id = nextId++;
    waiting.set(id, (res) => {
      const body = Buffer.from(res.body, "base64").toString();
      resolve({ ok: res.status < 400, status: res.status, json: async () => JSON.parse(body) });
    });
    const payload = init?.body ? Buffer.from(String(init.body)).toString("base64") : "";
    child.stdin.write(JSON.stringify({ id, method: init?.method ?? "GET", path: String(url), headers: { "content-type": "application/json" }, body: payload }) + "\n");
  });

const m = await import(pathToFileURL(bundle).href);
const time = async (label, f) => {
  const t = performance.now(), r0 = rpc;
  const out = await f();
  console.log(`${label.padEnd(40)} ${(performance.now() - t).toFixed(0).padStart(6)} ms  ${String(rpc - r0).padStart(3)} rpc`);
  return out;
};

try {
  const totals = await time("totals", () => m.fetchGraphTotals());
  console.log(`    ${totals.nodes} nodes, ${totals.edges} edges, ${totals.communities} communities`);
  const galaxy = await time("galaxy (communities + links + layout)", () => m.fetchGalaxy());
  console.log(`    ${galaxy.nodes.length} stars, ${galaxy.edges.length} links`);
  const cs = await m.fetchCommunities();
  // Default target: a mid-sized community (one that streams more than one page), else the largest.
  const target = cs.find((c) => c.id === flag("community")) ?? cs.find((c) => c.memberCount > 300 && c.memberCount < 1500) ?? cs[0];
  const bloom = await time(`bloom ${target.id}`, () => m.fetchCommunityMembers(target.id, { offset: 0, limit: m.BLOOM_MEMBER_LIMIT }));
  console.log(`    ${bloom.nodes.length} members (of ${bloom.total})`);
  const first = await time("drill: first page + edges + layout", () => m.fetchCommunityGraph(target.id));
  console.log(`    ${first.data.nodes.length} of ${first.total} members, ${first.data.edges.length} edges`);
  if (first.data.nodes.length < first.total) {
    const shown = new Set(first.data.nodes.map((n) => n.id));
    const page = await time("stream: next page", () => m.fetchCommunityMembers(target.id, { offset: first.data.nodes.length, limit: m.REVEAL_MEMBER_LIMIT }));
    page.nodes.forEach((n) => shown.add(n.id));
    const edges = await time("stream: edges touching the page", () => m.fetchEdgesTouching(page.nodes.map((n) => n.id), shown));
    console.log(`    +${page.nodes.length} members, +${edges.length} edges`);
  }
  const hub = first.data.nodes[0];
  const conns = await time(`detail: connections (${hub.name})`, () => m.fetchNodeConnections(hub.id));
  const info = await time("detail: node info", () => m.fetchNodeInfo(hub.id));
  console.log(`    ${info.kind} ${info.file_path}:${info.start_line}; ${conns.filter((c) => c.direction === "in").length} in, ${conns.filter((c) => c.direction === "out").length} out`);
  for (const sid of new Set([hub.id, flag("impact")].filter(Boolean))) {
    const r = await time(`blast radius: ${sid.split(":").slice(-2, -1)[0] ?? sid}`, () => m.fetchImpact(sid));
    console.log(`    ${r.total} dependents (${Object.entries(r.counts).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(", ")}), ${r.callees.length} callees`);
  }
  for (const q of (flag("search") ?? hub.name).split(",")) {
    const hits = await time(`search ${JSON.stringify(q)}`, () => m.searchSymbols(q));
    console.log(`    top: ${hits.slice(0, 3).map((h) => `${h.name} [${h.kind}]`).join(" | ")}`);
  }
  const dead = await time("dead code: counts per community", () => m.fetchDeadCounts());
  const sum = dead.reduce((t, c) => [t[0] + c.dead, t[1] + c.possibly], [0, 0]);
  console.log(`    ${sum[0]} confirmed dead, ${sum[1]} possibly dead, in ${dead.length} communities`);
  const deadHere = await time(`dead code: members of ${target.id}`, () => m.fetchDeadMembers(target.id));
  console.log(`    ${deadHere.length} flagged`);
  const ref = flag("ref");
  if (ref !== undefined) {
    const ch = await time(`changes: ${JSON.stringify(ref)}`, () => m.fetchChanges(ref));
    console.log(`    ${ch.files.length} files, ${ch.changed_total} changed symbols (radius from ${ch.analysed}); ${Object.entries(ch.counts).map(([k, v]) => `${v} ${k.toLowerCase()}`).join(", ")}`);
    const ids = [...new Set([...ch.changed.map((c) => c.id), ...ch.affected.map((a) => a.id)])];
    const where = await time("changes: communities of those symbols", () => m.fetchCommunitiesOf(ids));
    console.log(`    ${where.size} of ${ids.length} symbols placed in a community; ${new Set(where.values()).size} communities touched`);
  }
  const ends = flag("trace")?.split(",");
  if (ends?.length === 2) {
    for (const all of [false, true]) {
      const t = await time(`path: ${all ? "any edge" : "calls"}`, () => m.fetchTrace(ends[0], ends[1], all)).catch((e) => {
        console.log(`    ${e.message}`);
        return null;
      });
      if (!t) continue;
      const p = t.paths[0] ?? t.reverse;
      const via = p ? p.steps.map((s) => s.name).join(" -> ") : "none";
      console.log(`    ${t.paths.length} paths${t.paths.length ? "" : t.reverse ? " (reverse shown)" : ""}, searched ${t.searched_hops} hops, tool ${Math.round(t.elapsed_ms)} ms: ${via}`);
      if (p) {
        const where = await time("path: communities of its steps", () => m.fetchCommunitiesOf(p.steps.map((s) => s.id)));
        console.log(`    crosses ${new Set(where.values()).size} communities`);
      }
    }
  }
} finally {
  stopping = true;
  child.kill();
  fs.rmSync(path.dirname(bundle), { recursive: true, force: true });
}
