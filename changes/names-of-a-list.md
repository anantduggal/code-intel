Changed

- **An edit of something that a Python file lists in `__all__` is quicker to be in the answers.** An update took such an edit for one of every name
  in the list, so a package with a long list had all its users read again. In pytest one more class in `__all__` read 143 other files again.
  - Your next build builds the graph once in full.
