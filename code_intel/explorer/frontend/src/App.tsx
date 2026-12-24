import { Fragment, useCallback, useEffect, useState } from "react";
import { drawing } from "@/api/rpc";
import { Claims } from "@/components/Claims";
import { Names } from "@/components/Names";
import { Path } from "@/components/Path";
import { Rows } from "@/components/Rows";
import { Search } from "@/components/Search";
import { type Place, HOME, address, answered, around, into, placeOf } from "@/lib/place";
import type { Drawing, Outside } from "@/lib/types";
import { count, n, whyEmpty } from "@/lib/words";

/** The page: a title, three sentences, and the drawing that shows them. */
export function App() {
  const [place, setPlace] = useState<Place>(() => placeOf(window.location.hash));
  const [shown, setShown] = useState<{ at: Place; drawing: Drawing } | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const moved = () => setPlace(placeOf(window.location.hash));
    window.addEventListener("hashchange", moved);
    return () => window.removeEventListener("hashchange", moved);
  }, []);

  useEffect(() => {
    let current = true;
    setError("");
    drawing(place).then(
      (d) => {
        if (!current) return;
        setShown({ at: place, drawing: d });
        window.scrollTo(0, 0);
        document.title = `${d.one?.name ?? d.project} - code-intel`;
      },
      (e: unknown) => current && setError(e instanceof Error ? e.message : String(e)),
    );
    return () => {
      current = false;
    };
  }, [place]);

  const go = useCallback((to: Place) => {
    window.location.hash = address(to);
  }, []);

  useEffect(() => {
    const scope = shown?.at === place ? answered(place, shown.drawing).scope : place.scope;
    const key = (e: KeyboardEvent) => {
      if (e.target instanceof HTMLInputElement || e.metaKey || e.ctrlKey || e.altKey) return;
      const at = scope.at;
      if (e.key === "Escape") go(place.names ? { ...place, names: 0 } : place.path || Object.keys(place.question).length ? { ...HOME, scope } : HOME);
      if (e.key === "d") go(place.question.dead === undefined ? { ...HOME, scope: at ? {} : scope, question: { dead: "" } } : { ...HOME, scope });
      if (e.key === "c") go(place.question.changes === undefined ? { ...HOME, scope: at ? {} : scope, question: { changes: "" } } : { ...HOME, scope });
      if (e.key === "p") go(place.path && !place.path.to && at ? { ...HOME, path: { ...place.path, to: at } } : { ...HOME, scope, path: { from: at ?? "", to: "", all: false } });
      if (e.key === "i" && at) go({ ...HOME, question: { break: at } });
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [place, shown, go]);

  if (!shown) return <main className="alone">{error || "Reading the graph"}</main>;
  const { drawing: d } = shown;
  const at = answered(shown.at, d);
  const way = around(at, d.project, d.group);
  const title = d.one?.name ?? (at.path?.from ? "Path" : (way.at(-1)?.name ?? d.project));
  return (
    <>
      <header>
        <nav className="where" aria-label="Where">
          <span>code-intel explore</span>
          {way.slice(0, -1).map((step) => (
            <a key={step.name + address(step.place)} href={address(step.place)}>{step.name}</a>
          ))}
        </nav>
        <Questions place={at} drawing={d} />
        <span className="built">{d.commit && `commit ${d.commit.slice(0, 8)}, `}{d.built && `built ${new Date(d.built).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" })}`}</span>
      </header>
      <div className="head">
        <h1 style={{ fontSize: `clamp(26px, ${(88 / Math.max(14, title.length)).toFixed(2)}vw, 64px)` }}>{title}</h1>
        <Search onPick={(found) => go(found.at && at.path?.from && !at.path.to ? { ...HOME, path: { ...at.path, to: found.at } } : into(shown.at, found.at ? { at: found.at } : { in: found.in }))} />
      </div>
      <main aria-busy={shown.at !== place} data-testid="drawing" data-level={d.level}>
        {error && <p className="error">{error}</p>}
        {d.gone && <p className="error" data-testid="gone">{d.gone} is not in this graph.{!at.scope.in && !at.scope.group && !at.scope.at && " This is the whole project."}</p>}
        {d.none && <p className="error" data-testid="none">No {d.none} here. This is everything in it.</p>}
        {d.looked_at ? (
          <section className="empty" data-testid="empty">
            <h2>This graph holds no function and no class.</h2>
            {whyEmpty(d.looked_at).map((line) => <p key={line}>{line}</p>)}
          </section>
        ) : at.path ? (
          <Path key={address(at)} path={at.path} go={go} />
        ) : (
          <>
            <Claims place={at} drawing={d} go={go} />
            {at.names && d.mark ? <Names mark={d.mark} place={at} /> : <Rows key={address(shown.at)} drawing={d} place={at} />}
            {!at.names && (!!d.one?.holds.length || !!d.outside?.length || !!d.file_outside?.length || !!d.together?.length || !!d.steps?.length) && (
              <footer data-testid="outside">
                {!!d.one?.holds.length && <span>In it: <Links to={d.one.holds} place={at} />. </span>}
                {!!d.outside?.length && <span>From outside the project: <Links to={d.outside} place={at} />. </span>}
                {!!d.file_outside?.length && <span>Its file imports from outside the project: <Links to={d.file_outside} place={at} />. </span>}
                {!!d.together?.length && <span>{d.one ? "Its file" : "It"} often changes together with {d.together.map((file, k) => <Fragment key={file}>{k > 0 && ", "}<a href={address(into(at, { in: file }))}>{file}</a></Fragment>)}. </span>}
                {!!d.steps?.length && <span>A step of {d.steps.slice(0, 5).join(", ")}{d.steps.length > 5 && ` and ${n(d.steps.length - 5)} more`}.</span>}
              </footer>
            )}
            {!!d.tests?.files && (
              <footer>
                <span>Tests are not drawn: <a href={address({ ...at, names: 0, scope: { ...at.scope, skip: undefined, tests: "1" } })} data-testid="tests">{!!d.tests.count && `${count(d.tests.count, "function or class", "functions and classes")} in `}{count(d.tests.files, "file")}</a>.</span>
              </footer>
            )}
          </>
        )}
      </main>
    </>
  );
}

const Links = ({ to, place }: { to: Outside[]; place: Place }) =>
  to.map((x, k) => <Fragment key={x.id}>{k > 0 && ", "}<a href={address(into(place, { at: x.id }))}>{x.name}</a></Fragment>);

/** What the red can show, and how the rows are cut. */
function Questions({ place, drawing: d }: { place: Place; drawing: Drawing }) {
  const { question, path } = place;
  const scope = place.scope.at ? {} : place.scope;
  const red = path ? "path" : question.changes !== undefined ? "changes" : question.dead !== undefined ? "dead" : "break";
  const link = (name: string, on: boolean, to: Place, title?: string) => (
    <a key={name} href={address(to)} className={on ? "on" : ""} title={title}>{name}</a>
  );
  const whole = !place.scope.in && !place.scope.group && !place.scope.at;
  return (
    <nav className="ask" aria-label="Show">
      {link("What can break", red === "break", { ...HOME, scope: place.scope })}
      {link("Changes", red === "changes", { ...HOME, scope, question: { changes: question.changes ?? "" } }, "What a diff changes and what that can break (c)")}
      {link("Dead code", red === "dead", { ...HOME, scope, question: { dead: "" } }, "What nothing uses (d)")}
      {link("Path", red === "path", { ...HOME, scope: place.scope, path: { from: place.scope.at ?? "", to: "", all: false } }, "The way from one function to another (p)")}
      {whole && !path && !!d.groups && (
        <>
          <i />
          {link("Folders", !place.scope.by, { ...place, scope: {} })}
          {link("Groups", place.scope.by === "group", { ...place, scope: { by: "group" } }, "What calls each other, wherever it lies")}
        </>
      )}
    </nav>
  );
}
