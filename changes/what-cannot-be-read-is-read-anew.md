Fixed

- **`code-intel dead` no longer calls a function unused whose only use stands in a file that Python cannot read.** A build takes the names that stand in
  such a file for uses. An update did not: a use that came or went there after the last whole build was missed, as in a new file that is half written or in
  code for an older Python (`asyncio.async(...)`). A file that could be read before and has a syntax error now still answers as it was.
