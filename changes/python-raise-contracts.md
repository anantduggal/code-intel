Fixed
- Python reviews no longer claim that an exception has stopped reaching callers when its raise disappears from a function body. Moving a raise into a helper no longer produces a false warning about the caller's exception handler.
