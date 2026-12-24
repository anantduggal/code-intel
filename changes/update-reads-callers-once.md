Changed

- **An update after a Python edit reads fewer files again.** The possible links from a call on a base class to the methods of its subclasses are
  derived anew by every update, so an edit of a subclass's file no longer has the calls of all those callers read again.
