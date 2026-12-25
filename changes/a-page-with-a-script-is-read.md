Fixed

- **A Svelte or Vue page is no longer called unreadable while it is fine.** After an edit of the markup, such as one more button, a question said "cannot be read now,
  line 9 has a syntax error" and answered with the page as it was before. It reads the page as the build does now. A page that is half written is still told.
