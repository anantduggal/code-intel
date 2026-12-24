import { useEffect, useState } from "react";
import { trace } from "@/api/rpc";
import { type Place, HOME, address } from "@/lib/place";
import type { Drawing, Row, TraceResult, TraceStep } from "@/lib/types";
import { count } from "@/lib/words";
import { Rows } from "./Rows";
import { Search } from "./Search";

/** The name in an id: "shop.py:Cart.pay:Method", or "endpoint:GET:/cart/:id". */
const nameOf = (id: string) => (/:[A-Z]\w*$/.test(id) ? id.split(":").at(-2)! : id.replace(/^\w+:/, "").replace(":", " "));

/** The way from one definition to another: the `trace` tool's answer, shortest first, each step a row. */
export function Path({ path, go }: { path: NonNullable<Place["path"]>; go: (to: Place) => void }) {
  const [said, setSaid] = useState<TraceResult | null>(null);
  const [error, setError] = useState("");
  const [shown, setShown] = useState(0);
  const { from, to, all } = path;
  useEffect(() => {
    if (!from || !to) return;
    trace(from, to, all).then((r) => (r.error ? setError(r.error) : setSaid(r)), (e: unknown) => setError(String(e)));
  }, [from, to, all]);
  const at = (change: Partial<typeof path>): Place => ({ ...HOME, path: { ...path, ...change } });

  if (!from || !to)
    return (
      <section className="ends">
        <h2>From</h2>
        {from ? <p><b>{nameOf(from)}</b> <a href={address(at({ from: "" }))}>Another one</a></p> : <Search label="Where the way starts" onPick={(f) => f.at && go(at({ from: f.at }))} />}
        <h2>To</h2>
        {to ? <p><b>{nameOf(to)}</b></p> : <Search label="Where it ends" onPick={(f) => f.at && go(at({ to: f.at }))} />}
      </section>
    );
  const missing = said && !said.paths.length;
  const way = said && (said.paths[shown] ?? said.reverse);
  const [a, b] = [nameOf(from), nameOf(to)];
  return (
    <>
      <section className="grid claims" data-testid="path">
        <div className="wide">
          <h2>{error || (!said ? "Looking for the way" : missing ? `No way from ${a} to ${b} was found.` : `${a} ${way!.sure ? "reaches" : "may reach"} ${b} in ${count(way!.hops, "step")}.`)}</h2>
          {missing && said.reverse && <p>The other way there is one: {b} reaches {a}.</p>}
          {missing && !said.reverse && <p>Not within {said.max_hops} steps{all ? "" : ". Every link also follows imports and types"}.</p>}
          {way && !way.sure && way.steps.every((x) => x.sure) && <p>Each step is likely, all of them together are not sure.</p>}
          {said?.truncated && <p>The search was cut, so a way may be missing.</p>}
          {said && said.paths.length > 1 && (
            <p className="pick">{said.paths.map((p, k) => <button key={k} className={k === shown ? "on" : ""} onClick={() => setShown(k)}>{count(p.hops, "step")}</button>)}</p>
          )}
        </div>
        <div>
          <h2>{""}</h2>
          <p className="pick">
            <a className={all ? "" : "on"} href={address(at({ all: false }))}>calls only</a>
            <a className={all ? "on" : ""} href={address(at({ all: true }))}>every link</a>
          </p>
        </div>
        <div>
          <h2>{""}</h2>
          <p className="links"><a href={address(at({ from: to, to: from }))}>The other way</a><a href={address(at({ from: "", to: "" }))}>Another path</a></p>
        </div>
      </section>
      {way && <Rows key={shown} drawing={asDrawing(way.steps)} place={HOME} />}
    </>
  );
}

/** The steps as rows, each with how it leads to the next. A step that only may be is not red. */
export function asDrawing(steps: TraceStep[]): Drawing {
  const how = (s?: TraceStep) => (s?.how ?? "").replace(/\bit\b/, "the next");
  const rows = steps.map((s, k): Row => ({
    label: s.name,
    sub: `${s.file}${s.line ? `, line ${s.line}` : ""}`,
    open: { at: s.id },
    size: 0,
    code: [],
    hits: steps[k + 1]?.sure === false ? 0 : 1,
    names: [{ id: s.id, name: s.name, why: how(steps[k + 1]) }],
    end: k === steps.length - 1,
  }));
  const links = steps.slice(1).map((_, k): [number, number, number] => [k, k + 1, 1]);
  return { project: "", commit: "", built: "", level: "one", top: "", rows, links, red: links.filter(([, b]) => steps[b].sure), mark: null, looked_at: null };
}
