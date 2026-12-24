Fixed

- **`code-intel dead` no longer calls TypeScript and JavaScript code dead that is used without a call:** a function
  that is passed on, put in an object, exported by name or written as a tag, a member that is read
  (`module.operations` after an `import()` of a computed path), a getter, an override that its base calls, a default
  export that another file imports under a name of its own. "Confirmed" promised that no other code names the symbol,
  and for these languages nobody had looked. Existing graphs are built once more, by the next build or update.
