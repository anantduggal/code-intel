Fixed

- **Go: `diff-impact` no longer says "will break" of two places that go on compiling when an interface gets a method.** `append(all, more...)` hands over a list, and none of its
  elements, also where the list has a type with a name (`type shelf []Store`). And a type that embeds the interface has its methods without export, whatever field or method
  of that name it has itself, as `tracer` in opentelemetry-go: names without export of two packages are two names.
