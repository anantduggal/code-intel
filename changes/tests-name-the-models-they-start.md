Changed

- A test no longer finds `claude` or `codex` on the machine unless it names it, with `@pytest.mark.program("codex")`. GitHub's
  machines have neither, so a test that started one without saying so passed on a developer's machine and failed there.
  It could also have asked a real model.
