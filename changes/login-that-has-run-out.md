Changed

- **`code-intel review` goes to Claude where your Codex login no longer works.** Until now it sent the change to Codex and
  stopped with the error of its service, although a Claude was there. It now asks Codex for its account first; no model is
  asked for that, and nothing of the change is in it. Where the login is refused, Claude reviews and checks, and a line says why and how to
  log in again. Without a Claude, and where Codex is named (`--backend codex`, `--checker codex`, also with
  `--verify`), it stops with that sentence before anything is sent.
