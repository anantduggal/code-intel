Fixed

- **C: a macro that its header takes back again no longer hides a function.** After `#define fetch other`, `#undef fetch` and a function
  `fetch` in one header, a call of `fetch` led to the macro, and the function was called dead.
