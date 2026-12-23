Added

- **`code-intel review` tells a released Go name that stays and is something else now.** A function takes or gives other types, a field has another
  type, an interface asks for one more method: whoever uses your module no longer compiles, and the review said nothing. It says so once, with
  the text of the release beside the new one, as a warning where a call as it stands breaks (also `Load(nil)` or `Count(1)` for a function that
  gets type parameters), and as a note where only code that takes the function for a value does.
