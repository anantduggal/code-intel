import { type Place, address, into } from "@/lib/place";
import { Fragment } from "react";
import type { Mark, NamedAt, RemovedSymbol } from "@/lib/types";
import { GRADES, REMOVED, count, n } from "@/lib/words";

/** Everything that is marked, by name: where it is and why. */
export function Names({ mark, place }: { mark: Mark; place: Place }) {
  const code = mark.names.filter((x) => !x.test);
  const tests = mark.names.filter((x) => x.test);
  const perhaps = code.filter((x) => !x.sure);
  const pages = <Pages mark={mark} place={place} />;
  return (
    <div data-testid="names">
      {pages}
      {mark.kind !== "dead" ? (
        <>
          <Table rows={code.filter((x) => x.sure)} place={place} />
          {perhaps.length > 0 && <h3>Perhaps, the way to them is not sure: {n(mark.perhaps)}</h3>}
          <Table rows={perhaps} place={place} />
        </>
      ) : GRADES.map((title, rank) => {
        const rows = code.filter((x) => x.rank === rank);
        return rows.length > 0 && <Fragment key={title}><h3>{title}: {n([mark.certain, mark.direct, mark.perhaps][rank])}</h3><Table rows={rows} place={place} /></Fragment>;
      })}
      {tests.length > 0 && <h3>In tests: {n(mark.in_tests)}</h3>}
      <Table rows={tests} place={place} />
      {pages}
      {mark.removed?.map((x) => <Removed key={x.file_path + x.name} gone={x} />)}
      {mark.notes?.map((note) => <p key={note} className="grey">Note: {note}.</p>)}
    </div>
  );
}

/** Which names of a long list these are, and the way to the others. */
function Pages({ mark: m, place }: { mark: Mark; place: Place }) {
  if (m.names.length === m.listed) return null;
  const end = m.start + m.names.length;
  return (
    <p className="links pages">
      <span>{m.names.length ? `${n(m.start + 1)} to ${n(end)} of ${n(m.listed)}` : `There are ${n(m.listed)}`}.</span>
      {place.names > 1 && <a href={address({ ...place, names: m.names.length ? place.names - 1 : 1 })}>{m.names.length ? "The ones before" : "The first ones"}</a>}
      {end < m.listed && m.names.length > 0 && <a href={address({ ...place, names: place.names + 1 })}>The next ones</a>}
    </p>
  );
}

function Table({ rows, place }: { rows: NamedAt[]; place: Place }) {
  return rows.map((x) => (
    <div className="grid list" key={x.id}>
      <a className="wide" href={address(into(place, x.open))}>{x.name}{x.kind === "Import" && " (import)"}</a>
      <span className="grey">{x.kind === "File" ? "outside of functions" : `${x.file}, line ${x.line}`}</span>
      <span>{x.why}</span>
    </div>
  ));
}

function Removed({ gone }: { gone: RemovedSymbol }) {
  return (
    <div className="grid list">
      <span className="wide"><b>{gone.name}</b> <span className="grey">removed from {gone.file_path}</span></span>
      <span className="both">
        {REMOVED.map(([key, title]) => gone[key].length > 0 && <span key={key}>{title}: {gone[key].map((u) => `${u.file_path}, ${count(u.lines.length, "line")} (${u.lines.slice(0, 5).join(", ")})`).join("; ")}. </span>)}
      </span>
    </div>
  );
}
