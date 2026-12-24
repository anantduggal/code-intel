Fixed

- **After an edit in Python every line of a call is still there.** A function that makes an `Item` itself, and may make one through a
  subclass (`self.item()`), has one link for both. After an edit elsewhere that link lost the first line, or kept the second when the
  subclass no longer held an `Item`. It is what a fresh build says now.
