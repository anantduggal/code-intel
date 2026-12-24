// What each step of a visit costs: the page's own questions (src/api/rpc.ts) against the real `create_serve_app`. No browser and
// no socket: the app runs behind serve_pipe.py, and fetch() is routed to it. The times in docs/explorer.md come from here.
//
// usage (in code_intel/explorer/frontend, after npm ci):  npm run replay -- <graph.db> [address ...]
// An address is what stands behind the page's "#", such as '#/?in=src/' or '#/?changes=main...HEAD'; without one: a first visit.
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
const [db, ...addresses] = process.argv.slice(2);
if (!db) {
  console.error("usage: npm run replay -- <graph.db> ['#/?in=src/' ...]");
  process.exit(2);
}

const folder = fs.mkdtempSync(path.join(os.tmpdir(), "explorer-replay-"));
const bundle = path.join(folder, "page.mjs");
const stdin = { contents: 'export * from "./src/api/rpc.ts"; export * from "./src/lib/place.ts";', resolveDir: frontend };
await build({ stdin, bundle: true, platform: "node", format: "esm", outfile: bundle, alias: { "@": path.join(frontend, "src") }, logLevel: "warning" });

const [cmd, ...pre] = process.env.CODE_INTEL_PYTHON ? [process.env.CODE_INTEL_PYTHON] : ["uv", "run", "--project", repo, "python"];
const child = spawn(cmd, [...pre, path.join(here, "serve_pipe.py"), path.resolve(db)], { cwd: repo, stdio: ["pipe", "pipe", process.env.REPLAY_LOG ? "inherit" : "ignore"] });
const waiting = new Map();
let ready;
const isReady = new Promise((r) => (ready = r));
createInterface({ input: child.stdout }).on("line", (line) => {
  const said = JSON.parse(line);
  if (said.ready) return ready();
  waiting.get(said.id)?.(said);
  waiting.delete(said.id);
});
await isReady;
let next = 1;
globalThis.fetch = (url, init) =>
  new Promise((resolve) => {
    const id = next++;
    waiting.set(id, (res) => resolve({ ok: res.status < 400, status: res.status, json: async () => JSON.parse(Buffer.from(res.body, "base64").toString()) }));
    child.stdin.write(JSON.stringify({ id, method: init.method, path: String(url), headers: { "content-type": "application/json" }, body: Buffer.from(init.body).toString("base64") }) + "\n");
  });

const page = await import(pathToFileURL(bundle).href);
const time = async (what, ask) => {
  const start = performance.now();
  const answer = await ask();
  console.log(`${String(Math.round(performance.now() - start)).padStart(6)} ms  ${what}`);
  return answer;
};
const visit = (at) => time(at, () => page.drawing(page.placeOf(at)));
const first = await visit("#/");
const top = first.mark?.subject;
const steps = addresses.length ? addresses : ["#/?dead", "#/?by=group", ...first.rows.slice(0, 2).map((r) => page.address(page.into(page.HOME, r.open))), ...(top ? [page.address(page.into(page.HOME, { at: top.id }))] : [])];
for (const at of steps) await visit(at);
if (top) await time(`search ${top.name}`, () => page.find(top.name));
child.stdin.end();
fs.rmSync(folder, { recursive: true, force: true });
