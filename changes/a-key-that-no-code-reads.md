Fixed

- **A review says "No code reads `KEY` any more" only where the word is gone from all code.** It knew a few ways to read a setting, `settings.key`
  or `os.environ["KEY"]`, and took every other one for none: a project with twelve readers of `cfg.keepalive` that lost one was told that no code
  reads it. The word is looked up in every file of code now, in any language, and in `${KEY}` of a compose file; tests count on neither side.
  Two warnings that were wrong nearly always are gone: "is renamed to", where two keys had only changed places, and "defaults to … but to …
  elsewhere". Where a changed key is read, set and documented is still listed.
