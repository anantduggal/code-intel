import { type CSSProperties, useLayoutEffect, useRef, useState } from "react";
import { type Place, address, into, within } from "@/lib/place";
import type { Drawing, Row } from "@/lib/types";
import { n } from "@/lib/words";
import { type Fold, arcs, folded, heights, shown } from "@/lib/lines";

const CODE = 20;

/** The drawing: a row for each part, a line from each to what it uses, and in red what the question marks. */
export function Rows({ drawing: d, place }: { drawing: Drawing; place: Place }) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  /** The room for the rows, and where they came to stand: in a narrow window text decides how high a row is. */
  const [size, setSize] = useState({ room: 600, left: 0, wide: 0, high: [] as number[] });
  useLayoutEffect(() => {
    const el = box.current!;
    const measure = () => {
      const lines = el.querySelector<HTMLElement>(".lines");
      const high = [...el.querySelectorAll<HTMLElement>(".row")].map((r) => r.getBoundingClientRect().height);
      const next = { room: window.innerHeight - (el.getBoundingClientRect().top + window.scrollY) - 66, left: lines?.offsetLeft ?? 0, wide: lines?.clientWidth ?? 0, high };
      setSize((old) => (JSON.stringify(old) === JSON.stringify(next) ? old : next));
    };
    measure();
    const seen = new ResizeObserver(measure);
    seen.observe(el);
    window.addEventListener("resize", measure);
    return () => {
      seen.disconnect();
      window.removeEventListener("resize", measure);
    };
  });

  const f: Fold = folded(d, open);
  const big = d.level === "function" && d.rows.length <= 4;
  const high = heights(f.rows, d.level, size.room, CODE);
  /** Of rows of the same kind: a function is measured in lines, a file in functions. */
  const most = (row: Row) => Math.max(1, ...f.rows.filter((r) => !r.open.at === !row.open.at).map((r) => r.size));
  const one = d.level === "one";
  return (
    <div className={`rows${big ? " big" : ""}${one ? " one" : ""}`} ref={box} style={big ? { "--letters": Math.max(5, ...f.rows.map((r) => r.label.length)) } as CSSProperties : undefined}>
      {f.rows.map((r, k) => (
        <div className="grid row" key={k} style={{ height: high[k] }} data-testid="row">
          <div className="name">
            {r.more ? <button onClick={() => setOpen(true)}>{r.label}</button> : (r.end && one) || address(within(place, r.open)) === address(place) ? <b>{r.label}</b> : <a href={address(within(place, r.open))}>{r.label}</a>}
            <small>{r.sub}</small>
          </div>
          <div className="size">
            {r.code.length ? <Code row={r} call={one ? d.one!.name : d.mark?.subject?.name} /> : !one && !r.more && r.size > 0 && <Bar row={r} most={most(r)} unit={r.open.at ? "lines" : ""} />}
          </div>
          <div className="lines" />
          <div className="says">{r.more ? null : one ? <Via row={r} /> : <Hits row={r} place={place} level={d.level} />}</div>
        </div>
      ))}
      {size.high.length === f.rows.length && <Lines links={f.links} red={f.red} rows={f.rows} high={size.high} wide={size.wide} left={size.left} />}
    </div>
  );
}

function Bar({ row, most, unit }: { row: Row; most: number; unit: string }) {
  const share = unit ? (row.hits ? 1 : 0) : Math.min(1, row.hits / Math.max(1, row.size));
  return (
    <>
      <span className="bar" style={{ width: `${(78 * row.size) / most}%` }}>{share > 0 && <i style={{ width: `${100 * share}%` }} />}</span>
      <span className="n">{n(row.size)}{unit && (row.size === 1 ? " line" : ` ${unit}`)}</span>
    </>
  );
}

/** The lines of a definition as they stand in the file; where it calls what changes, that is red. */
function Code({ row, call }: { row: Row; call?: string }) {
  const word = call?.split(".").at(-1);
  const cut = Math.min(...row.code.filter((l) => l.trim()).map((l) => l.search(/\S/)));
  const only = row.code.length === 1;
  return (
    <pre>
      {row.code.map((line, k) => {
        const { text, at } = shown(line.slice(cut), row.end ? undefined : word, only);
        return <div key={k}>{at < 0 ? text : <>{text.slice(0, at)}<em>{text.slice(at, at + word!.length)}</em>{text.slice(at + word!.length)}</>}</div>;
      })}
    </pre>
  );
}

function Via({ row }: { row: Row }) {
  if (row.end) return null;
  return row.via ? <span className="grey">{`it ${row.via.replace(" it", " this")}`}</span> : <span className={row.hits ? "red" : "grey"} title={row.names[0]?.why}>{row.names[0]?.why}</span>;
}

/** What is marked in a row: how many, and the first by name. */
function Hits({ row, place, level }: { row: Row; place: Place; level: Drawing["level"] }) {
  if ((level === "function" || row.open.at) && !row.many) return row.end ? <b className="red">the change is here</b> : row.hits ? <span className="red">{row.names[0].why}</span> : null;
  if (!row.hits) return <><b className="n grey">0</b>{row.end && <b className="red">the change is here</b>}</>;
  const shown = row.names.slice(0, 2);
  return (
    <>
      <b className="n red">{n(row.hits)}</b>
      <span className="names">
        {shown.map((x, k) => <span key={x.id}>{k > 0 && ", "}<a href={address(into(place, { at: x.id }))} title={x.why}>{x.name}</a></span>)}
      </span>
      {row.hits > shown.length && <a className="more" href={address({ ...within(place, row.open), names: 1 })} title="All of them by name">+{n(row.hits - shown.length)}</a>}
    </>
  );
}

interface LinesProps {
  links: Drawing["links"];
  red: Drawing["red"];
  rows: Row[];
  high: number[];
  wide: number;
  left: number;
}

function Lines({ links, red, rows, high, wide, left }: LinesProps) {
  if (!wide) return null;
  const { width, axis, grey, reds, y } = arcs(links, red, high, wide);
  const touched = new Set(red.flatMap(([a, b]) => [a, b]));
  return (
    <svg className="arcs" style={{ left }} width={width} height={high.reduce((a, b) => a + b, 0)} aria-hidden="true">
      {grey.map((p, k) => <path key={k} d={p.d} strokeWidth={p.w} />)}
      {reds.map((p, k) => <path key={`r${k}`} className="r" d={p.d} strokeWidth={p.w} />)}
      {rows.map((r, k) => <rect key={k} className={touched.has(k) || r.end ? "r" : ""} x={axis - 4} y={y[k] - 4} width={8} height={8} />)}
    </svg>
  );
}
