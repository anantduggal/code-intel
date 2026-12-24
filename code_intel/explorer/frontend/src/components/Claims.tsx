import { Fragment, useEffect, useState } from "react";
import { type Place, HOME, address, into } from "@/lib/place";
import type { Drawing } from "@/lib/types";
import { hangsOn, madeOf, marked, markedBy, tested } from "@/lib/words";

interface Props {
  place: Place;
  drawing: Drawing;
  go: (to: Place) => void;
}

/** The three sentences over the drawing, each over its part: what this is made of, what hangs on what, what the red says. */
export function Claims({ place, drawing: d, go }: Props) {
  const m = d.mark;
  const one = d.one;
  const all = { ...place, names: place.names ? 0 : 1 };
  return (
    <section className="grid claims">
      <div className="wide">
        <h2><Breaking text={madeOf(d, place.scope.kind)} /></h2>
        {one && <Doc text={one.doc} />}
        <p>{one ? <Facts one={one} place={place} /> : <Filters place={place} drawing={d} />}</p>
      </div>
      <div>
        <h2><Breaking text={hangsOn(d)} /></h2>
        {!place.names && <p>{d.links.some(([a, b]) => a > b) ? "a line runs down to what is used, on the left: back up" : d.links.length ? "a line runs down to what is used" : ""}</p>}
      </div>
      <div className={m && (m.count || !m.perhaps) ? "red" : ""} data-testid="marked">
        <h2>{marked(d)}</h2>
        {m?.kind === "changes" && <Ref given={place.question.changes ?? ""} onAsk={(ref) => go({ ...place, question: { changes: ref } })} />}
        {m?.error && <p className="error">{m.error}</p>}
        <p className="links">
          <span>{markedBy(d)}</span>{" "}
          {!!m && !m.error && <span>{tested(m)}</span>}{" "}
          {!!m && (m.listed > 0 || !!m.removed?.length || !!m.notes?.length) && <a href={address(all)}>{place.names ? "Show the drawing" : "Show all by name"}</a>}{" "}
          {one && <a href={address({ ...HOME, question: { break: one.id } })} title="(i)">Show where in the project</a>}{" "}
          {one?.file && <a href={address({ ...HOME, scope: place.scope, path: { from: one.id, to: "", all: false } })} title="(p)">Path from here</a>}{" "}
          {!one && place.question.break && <a href={address(into({ ...place, question: {} }, { at: place.question.break }))}>Open it</a>}
        </p>
      </div>
    </section>
  );
}

/** A path may go on in the next line after a slash. */
const Breaking = ({ text }: { text: string }) => text.split(/(?<=\/)/).map((part, k) => <Fragment key={k}>{k > 0 && <wbr />}{part}</Fragment>);

function Doc({ text }: { text: string }) {
  const first = text.trim().split(/\n\s*\n/)[0];
  return first ? <p className="doc" title={text}>{first}</p> : null;
}

const UNUSED = ["The build found that nothing uses it", "Only dead code uses it", "It may be unused"];

function Facts({ one, place }: { one: NonNullable<Drawing["one"]>; place: Place }) {
  return (
    <>
      {one.file && <a href={address(into(place, { in: one.file }))}>Open its file</a>}{" "}
      {one.group && <a href={address(into(place, { group: one.group.id }))} title={one.group.name}>Open its group</a>}{" "}
      <button onClick={() => navigator.clipboard?.writeText(one.id)} title={`${one.id}: as the tools and the commands take it`}>Copy its id</button>{" "}
      {one.dead !== null && <span className={one.dead < 2 ? "red" : ""}>{UNUSED[one.dead]}: {one.reason}</span>}
    </>
  );
}

function Filters({ place, drawing: d }: { place: Place; drawing: Drawing }) {
  const { kind, calls } = place.scope;
  const to = (change: object) => address({ ...place, scope: { ...place.scope, ...change } });
  const kinds = (["function", "class", "type"] as const).filter((k) => kind === k || d.kinds?.[k]);
  return (
    <>
      <span>using others at the top, used by others at the bottom</span>{" "}
      {(kinds.length > 1 || kind) && (
        <span className="pick">
          <a className={kind ? "" : "on"} href={to({ kind: undefined })}>all</a>
          {kinds.map((k) => <a key={k} className={kind === k ? "on" : ""} href={to({ kind: k })}>{k === "class" ? "classes" : `${k}s`}</a>)}
        </span>
      )}
      <span className="pick">
        <a className={calls ? "" : "on"} href={to({ calls: undefined })}>every link</a>
        <a className={calls ? "on" : ""} href={to({ calls: "1" })}>calls only</a>
      </span>
    </>
  );
}

const PRESETS: [string, string][] = [["", "not committed"], ["HEAD~1", "last commit"], ["main...HEAD", "this branch"]];

/** Which diff: the working tree or any ref that `diff_impact` takes. */
function Ref({ given, onAsk }: { given: string; onAsk: (ref: string) => void }) {
  const [text, setText] = useState(given);
  useEffect(() => setText(given), [given]);
  return (
    <form
      className="ref"
      onSubmit={(e) => {
        e.preventDefault();
        onAsk(text.trim());
      }}
    >
      <input value={text} onChange={(e) => setText(e.target.value)} placeholder="a ref, such as main...HEAD" spellCheck={false} aria-label="Diff" />
      <span className="pick">
        {PRESETS.map(([ref, name]) => <button key={name} type="button" className={ref === given ? "on" : ""} onClick={() => onAsk(ref)}>{name}</button>)}
      </span>
    </form>
  );
}
