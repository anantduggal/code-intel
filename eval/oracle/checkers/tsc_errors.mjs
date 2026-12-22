#!/usr/bin/env node
// Prints every type error that names an oracle sentinel, one JSON object per line: {file, line, code, sentinels}.
//
// usage: node tsc_errors.mjs <repo_dir> --typescript <typescript package dir> --prefix oracle_req_ [--tsconfig path]...
//
// A missing argument is named in the error's related information, a wrong one in its message. Without --tsconfig the
// tsconfig.json at the root is used. A config that only lists references stands for those. No code of the repository runs.
import { createRequire } from 'node:module';
import fs from 'node:fs';
import path from 'node:path';

const args = process.argv.slice(2);
const values = (flag) => args.flatMap((a, i) => (a === flag ? [args[i + 1]] : []));
const repo = fs.realpathSync(args[0]);
const ts = createRequire(import.meta.url)(path.join(path.resolve(values('--typescript')[0]), 'lib', 'typescript.js'));
const named = new RegExp(`\\b${values('--prefix')[0]}(\\d+)\\b`, 'g');
const configs = values('--tsconfig').length ? values('--tsconfig') : ['tsconfig.json'];
const visited = new Set();
const checked = new Set(); // a file that several configs share is checked once
const UNUSED = new Set([6133, 6138, 6196, 6198]); // "declared but never read": about the sentinel itself, nothing broke

for (const config of configs) {
  let file = path.resolve(repo, config);
  if (fs.existsSync(file) && fs.statSync(file).isDirectory()) file = path.join(file, 'tsconfig.json');
  if (visited.has(file)) continue;
  visited.add(file);
  const read = ts.readConfigFile(file, ts.sys.readFile);
  if (read.error) throw new Error(`cannot read ${config}: ${ts.flattenDiagnosticMessageText(read.error.messageText, ' ')}`);
  const parsed = ts.parseJsonConfigFileContent(read.config, ts.sys, path.dirname(file), undefined, file);
  configs.push(...(parsed.projectReferences ?? []).map((r) => r.path)); // read later in this same loop
  if (!parsed.fileNames.length) continue;
  const options = { ...parsed.options, noEmit: true, skipLibCheck: true, composite: false, incremental: false, declaration: false };
  for (const key of ['tsBuildInfoFile', 'emitDeclarationOnly', 'isolatedDeclarations', 'declarationMap', 'outDir']) delete options[key];
  const program = ts.createProgram({ rootNames: parsed.fileNames, options });
  for (const source of program.getSourceFiles()) {
    const rel = path.relative(repo, source.fileName).split(path.sep).join('/');
    if (checked.has(rel) || rel.startsWith('..') || rel.includes('node_modules/') || source.isDeclarationFile) continue;
    checked.add(rel);
    for (const d of program.getSemanticDiagnostics(source)) {
      const texts = [d.messageText, ...(d.relatedInformation ?? []).map((r) => r.messageText)];
      const found = texts.flatMap((t) => [...ts.flattenDiagnosticMessageText(t, '\n').matchAll(named)].map((m) => Number(m[1])));
      if (!found.length || UNUSED.has(d.code)) continue;
      const line = source.getLineAndCharacterOfPosition(d.start).line + 1;
      console.log(JSON.stringify({ file: rel, line, code: d.code, sentinels: [...new Set(found)].sort((a, b) => a - b) }));
    }
  }
}
