Fixed

- `callers` and `impact` find a TypeScript constant that is exported below its declaration, as in `const api = make()` followed by `export { api }` or `export default api`. Before, they said that there is no such symbol.
