Fixed

- **`code-intel dead` no longer calls what only a configuration names confirmed dead:** the `globalSetup` of Jest in `package.json` or a JSON
  file, the `require` of `.mocharc.json` or `.mocharc.yml`, the `migrations` of `ormconfig.json`, the folder in a script such as `kysely
  migrate --folder src/migrations`. It is possibly dead, and the reason names the file and the line, so you see at once which tool has it.
