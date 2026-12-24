import type { LookedAt } from "./types";

const files = (n: number) => `${n.toLocaleString("en-US")} ${n === 1 ? "file" : "files"}`;

/** Why a built graph has no definition, in sentences: what the build looked at, and what came of it. */
export function whyEmpty(at: LookedAt): string[] {
  const out: string[] = [];
  const reads = `code-intel reads ${at.languages.join(", ")}.`;
  if (at.read) {
    const constants = at.constants ? `, only ${at.constants} ${at.constants === 1 ? "constant" : "constants"}` : "";
    out.push(`The build read ${files(at.read)} of code. No function and no class is defined there${constants}.`);
  } else if (at.skipped) out.push(`The build read no code: a setting kept ${files(at.skipped)} from it.`);
  else if (at.files === 0) out.push("The build found no file to read.");
  else {
    const kinds = at.endings.slice(0, 6).map(([ending, n]) => `${n} ${ending}`).join(", ");
    out.push(`The build looked at ${files(at.files)} (${kinds}${at.endings.length > 6 ? ", ..." : ""}). None is in a language that it knows.`, reads);
  }
  if (at.ignored.length) {
    const more = at.ignored.length > 3 ? ` and ${at.ignored.length - 3} more` : "";
    out.push(`Not read, because git ignores it: ${at.ignored.slice(0, 3).join(", ")}${more}.`);
  }
  if (at.languages_off.length) out.push(`Switched off for this build: ${at.languages_off.join(", ")}.`);
  if (at.left_out) out.push(`Left out by the project's own settings: ${files(at.left_out)}.`);
  return out;
}
