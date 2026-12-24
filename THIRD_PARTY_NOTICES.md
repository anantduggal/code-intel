# Third-party notices

code-intel is licensed under MIT + NO CLAUDE ([LICENSE](LICENSE)). It includes the following third-party material, which
keeps its own license.

## tree-sitter-go: tags query

- File: `pipeline/languages/queries/go-tags.scm` (verbatim copy of `queries/tags.scm`)
- Source: https://github.com/tree-sitter/tree-sitter-go, version 0.25.0
- License: MIT

```
The MIT License (MIT)

Copyright (c) 2014 Max Brunsfeld

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## tree-sitter-java: tags query

- File: `pipeline/languages/queries/java-tags.scm` (verbatim copy of `queries/tags.scm`)
- Source: https://github.com/tree-sitter/tree-sitter-java, version 0.23.5
- License: MIT

```
MIT License

Copyright (c) 2017 Ayman Nadeem

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## The 3D explorer bundle

- Files: `code_intel/explorer/static/` (built from `code_intel/explorer/frontend/`, whose `package-lock.json` pins
  every version). The bundle contains code from these npm packages, each under its own license; each license text
  is in that package's `LICENSE` file (`npm ci` in the frontend folder installs them).
- MIT: three, react, react-dom, scheduler, @react-three/fiber, @react-three/drei, three-stdlib,
  @react-three/postprocessing, d3-force-3d (and its d3 dependencies), radix-ui, clsx, tailwind-merge, zustand,
  its-fine, suspend-react, tailwindcss (generated CSS).
- Zlib: postprocessing. ISC: lucide-react. Apache-2.0: class-variance-authority.
- Fonts (SIL Open Font License 1.1, bundled as woff/woff2 so nothing is fetched at runtime): Inter (latin subset,
  weights 400-700, via @fontsource/inter) and JetBrains Mono (latin subset, 400/500, via @fontsource/jetbrains-mono).

## github-linguist: which files are lock files

- File: `code_intel/review/linguist.toml` (names taken from `lib/linguist/languages.yml` and `lib/linguist/generated.rb` by
  `tools/linguist_formats.py`)
- Source: https://github.com/github-linguist/linguist, version 9.8.2
- License: MIT

```
Copyright (c) 2017 GitHub, Inc.

Permission is hereby granted, free of charge, to any person
obtaining a copy of this software and associated documentation
files (the "Software"), to deal in the Software without
restriction, including without limitation the rights to use,
copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the
Software is furnished to do so, subject to the following
conditions:

The above copyright notice and this permission notice shall be
included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES
OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT
HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR
OTHER DEALINGS IN THE SOFTWARE.
```
