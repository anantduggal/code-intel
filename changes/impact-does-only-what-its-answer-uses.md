Changed

- **`impact` answers sooner about a symbol with many users.** It looks for each name only in the files that have it, and no longer reads pages of
  docs, of which it tells nothing. The answers stay the same but for one case: a second name that only a page of docs gives, `import X as Y`, is not
  looked for in the code any more. `callers` and `sites` still count the lines in docs.
