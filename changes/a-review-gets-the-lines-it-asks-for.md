Fixed

- **A review with the graph gets the lines that it asks for by number.** One long answer could take all the room, and the next question, for the very lines that decide, was refused. Now they come whole, up to
  200 of a place and 1,000 characters of a line, also as they were before the change (`shop/cart.py:b12-40`), and they count in what a review may read: when that is used up, one more round of questions gets answers, the lines whole and all else as far as
  there is room, and then it writes. Codex also cut the middle out of a long answer: where a script of the model asked for sixteen places at once, code-intel gave 1,408 lines and 578 reached the model. Now it hands on the
  whole of an answer, and the question tells the model the line with which a script of its own gets it whole, too. Where something had no room, the answer says so. And of a path like
  `shop/none.py` the review is told when there is no such file, and by `context` and `callers` how to read it when it was there only before the change. Before, it got lines from all over the project that have the file's ending in them.
