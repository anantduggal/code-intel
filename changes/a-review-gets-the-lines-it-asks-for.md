Fixed

- **A review with the graph gets the lines that it asks for by number, in every round.** One long answer could take all the room, and the next question, for the very lines that decide, was refused. They come
  as they were before the change, too (`shop/cart.py:b12-40`). What had no room is named in the answer. And where the file asked for does not exist, was there only before the change, or belongs to the change and
  was read by nobody yet, the review is told so. Before, it got lines from all over the project that have the file's ending in them.
