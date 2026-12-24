import type { Drawing, LookedAt, Mark } from "./types";

export const n = (x: number) => x.toLocaleString("en-US");
export const count = (x: number, one: string, more = `${one}s`) => `${n(x)} ${x === 1 ? one : more}`;

const list = (parts: string[]) => (parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : (parts[0] ?? ""));

/** What it is made of. */
export function madeOf(d: Drawing, kind = ""): string {
  if (d.one) return d.one.kind === "outside" ? "From outside the project." : `${d.one.kind} in ${d.one.file}, line ${d.one.line}.`;
  const { function: f = 0, class: c = 0, type: t = 0, constant = 0 } = d.kinds ?? {};
  if ((d.level === "folder" || d.level === "group") && f + c + t) {
    const kinds = list([f && "functions", c && "classes", t && "types"].filter(Boolean) as string[]);
    return `${count(d.parts ?? d.rows.length, d.level === "folder" ? "part" : "group")}, ${n(f + c + t)} ${kinds}.`;
  }
  const kinds = list([f && count(f, "function"), c && count(c, "class", "classes"), t && count(t, "type"), constant && count(constant, "constant")].filter(Boolean) as string[]);
  return kinds ? `${count(d.files ?? 0, "file")}, ${kinds}.` : `No ${kind || "function, class or type"} here${d.files ? `, in ${count(d.files, "file")}` : ""}.`;
}

/** What hangs on what. */
export function hangsOn(d: Drawing): string {
  if (d.one) {
    const sure = d.one.users - d.one.perhaps;
    const users = [sure && `${n(sure)} ${sure === 1 ? "uses" : "use"} it`, d.one.perhaps && `${n(d.one.perhaps)}${sure ? " more" : ""} may${sure ? "" : " use it"}`].filter(Boolean);
    const { entry = "", entries = 0 } = d.mark ?? {};
    const led = entries ? `${entries === 1 ? `${/^[aeiou]/.test(entry) ? "An" : "A"} ${entry} leads` : `${n(entries)} ${several(entry)} lead`} to it.` : "";
    const none = d.one.tests ? `Only tests are known to use it, ${n(d.one.tests)} of them.` : led ? "" : "No user of it was found.";
    return [users.length ? `${users.join(", ")}.` : none, led, d.one.uses && `It uses ${n(d.one.uses)}.`].filter(Boolean).join(" ");
  }
  if (d.base) return `${n(d.base.by)} of them use ${d.base.name.startsWith(d.top) ? d.base.name.slice(d.top.length) : d.base.name}.`;
  if (d.links.length === 0) return d.rows.length > 1 ? "No link between them was found." : "";
  const links = d.links.filter(([a, b]) => !d.rows[a].rest && !d.rows[b].rest); // "275 more" is nobody's name
  if (links.length === 0) return "";
  if (links.length === 1) return `${d.rows[links[0][0]].label} uses ${d.rows[links[0][1]].label}.`;
  const most = (end: 0 | 1) => {
    const k = d.rows.map((_, i) => links.filter((l) => l[end] === i).length);
    const row = k.indexOf(Math.max(...k));
    return { row: d.rows[row].label, k: k[row] };
  };
  const [used, user] = [most(1), most(0)];
  return used.k > 1 || user.k === 1 ? `${n(used.k)} of them ${used.k === 1 ? "uses" : "use"} ${used.row}.` : `${user.row} uses ${n(user.k)} of them.`;
}

/** What is marked outside of what is drawn, where nothing in it is. */
const notHere = (m: Mark) => (m.elsewhere ? `${n(m.elsewhere)} can break, none of them here.` : m.perhaps_elsewhere ? `${n(m.perhaps_elsewhere)} may break, none of them here.` : "");

/** What the red says. */
export function marked(d: Drawing): string {
  const m = d.mark;
  if (!m) return d.rows.length ? "No call of anything here was found." : "";
  if (m.error) return "This cannot be compared.";
  const them = d.level === "one" ? "" : " of them";
  if (m.kind === "dead") {
    if (m.certain) return `Nothing uses ${count(m.certain, "thing")} here.`;
    if (m.direct) return `Only dead code uses ${count(m.direct, "thing")} here.`;
    return m.perhaps ? "Nothing is surely unused here." : "No dead code found here.";
  }
  if (m.kind === "changes") {
    const what = m.changed_total ? count(m.changed_total, "change") : "";
    const here = m.elsewhere || m.perhaps_elsewhere ? " here" : "";
    if (m.count) return `${what && `${what}: `}${n(m.count)}${here} ${what ? "changed or can break" : "can break"}.`;
    if (m.perhaps) return `${what && `${what}: `}${n(m.perhaps)}${here} may break.`;
    if (what) return `${what}, none of them here.`;
    return notHere(m) || "No changed function, method or class in the graph.";
  }
  const name = d.level === "one" ? "it" : m.subject!.short;
  if (!m.count && m.perhaps) return `Change ${name}: ${n(m.perhaps)}${them} may break.`;
  if (!m.count && notHere(m)) return `Change ${name}: ${notHere(m)}`;
  if (!m.count && m.entry) return `Change ${name}: who comes by ${m.entries ? `its ${m.entry}` : "it"} can break.`;
  if (!m.count) return `Change ${name}: ${m.in_tests ? "only tests are known to use it" : "no user of it was found"}.`;
  const only = m.count <= 2 && d.level !== "one" ? list(m.names.slice(0, m.count).map((x) => x.short)) : `${n(m.count)}${them}`;
  return `Change ${name}: ${only} can break.`;
}

/** What the `diff_impact` tool says of the names that a diff removes, in its words. It says nothing of those that nothing names. */
export const REMOVED = [["referenced_by", "Removed, but still used"], ["rebound", "Removed, and another definition answers now"], ["unclear", "Unclear uses of removed names"]] as const;

/** The small line under what the red says. */
export function markedBy(d: Drawing): string {
  const m = d.mark;
  if (!m || m.error) return "";
  if (m.kind === "dead") {
    const more = m.certain || m.direct ? " more" : "";
    return [m.certain && m.direct && `Only dead code uses ${n(m.direct)} more.`, m.perhaps && `${n(m.perhaps)}${more} ${m.perhaps === 1 ? "is" : "are"} perhaps unused.`].filter(Boolean).join(" ");
  }
  const may = m.count && m.perhaps ? `; ${n(m.perhaps)} more may, the way to them is not sure` : !m.count && m.perhaps ? "the way to them is not sure" : "";
  if (m.kind === "changes") {
    const files = m.files?.length ? `${count(m.files.length, "file")} in the diff` : "No file of code in the diff";
    const gone = REMOVED.map(([key, title]) => [title, (m.removed ?? []).filter((x) => x[key].length).length] as const).filter(([, k]) => k);
    return [`${files}${m.other_files ? `, and ${n(m.other_files)} without code` : ""}${m.count ? may : may && `; ${may}`}.`, ...gone.map(([title, k]) => `${title}: ${n(k)}.`)].join(" ");
  }
  if (!m.count) return may || (!m.elsewhere && m.perhaps_elsewhere) ? `The way to them is not sure.` : (m.note ?? "");
  const elsewhere = m.elsewhere ? `; ${n(m.elsewhere)} more are not drawn here` : "";
  const how = !m.direct ? "through others that use it" : m.count === 1 ? "directly" : m.direct === m.count ? "all of them directly" : `${n(m.direct)} directly, the others through them`;
  return `${how}${elsewhere}${may}.`;
}

const several = (word: string) => word.replace(/y$/, "ie") + "s";

/** The grades of `code-intel dead`, as titles over their names. */
export const GRADES = ["Nothing uses them", "Only the ones above use them", "Perhaps unused"];

/** Which tests reach the red ones. */
export function tested(m: Mark): string {
  const [sure, may] = [m.test_files, m.test_files_perhaps];
  if (m.kind === "dead" || (m.kind === "changes" && !m.changed_total && !sure && !may)) return "";
  if (!sure) return may ? `${count(may, "test file")} may reach it.` : "No test was found that reaches it.";
  return `${count(sure, "test file")} ${sure === 1 ? "reaches" : "reach"} it${may ? `, ${n(may)} more may` : ""}.`;
}

/** Why a built graph has no definition, in sentences: what the build looked at, and what came of it. */
export function whyEmpty(at: LookedAt): string[] {
  const out: string[] = [];
  if (at.read) {
    const constants = at.constants ? `, only ${count(at.constants, "constant")}` : "";
    out.push(`The build read ${count(at.read, "file")} of code. No function and no class is defined there${constants}.`);
  } else if (at.skipped) out.push(`The build read no code: a setting kept ${count(at.skipped, "file")} from it.`);
  else if (at.files === 0) out.push("The build found no file to read.");
  else {
    const kinds = at.endings.slice(0, 6).map(([ending, k]) => `${k} ${ending}`).join(", ");
    out.push(`The build looked at ${count(at.files, "file")} (${kinds}${at.endings.length > 6 ? ", ..." : ""}). None is in a language that it knows.`);
    out.push(`code-intel reads ${at.languages.join(", ")}.`);
  }
  if (at.ignored.length) {
    const more = at.ignored.length > 3 ? ` and ${at.ignored.length - 3} more` : "";
    out.push(`Not read, because git ignores it: ${at.ignored.slice(0, 3).join(", ")}${more}.`);
  }
  if (at.languages_off.length) out.push(`Switched off for this build: ${at.languages_off.join(", ")}.`);
  if (at.left_out) out.push(`Left out by the project's own settings: ${count(at.left_out, "file")}.`);
  return out;
}
