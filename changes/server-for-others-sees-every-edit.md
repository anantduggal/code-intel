Fixed

- **A server for other machines sees every edit, also where a change of yours is hidden from git.** It then answers from a second folder
  without that change, and wrote this folder again only when the graph changed: a use that you wrote into a page of HTML, Markdown, SQL or CSS
  was missing in `callers` and `impact`, though they said that every line is as it is now. And an edit that you hid while a question brought
  the graph up to date was told once; the server looks again now, and refuses.
