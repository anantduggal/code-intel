Fixed

- The judge of TypeScript calls (`eval/oracle/ts_calls_oracle.mjs`) says where a call goes whose function was taken out of an object
  first (`const { save } = useCart(); save()`), as it does for `useCart().save()`. So far it named no target, left such calls out of
  every count, and called the graph's right links wrong. A method of a class that is named `call` or `apply` is that method, no longer
  a call of the object itself.
