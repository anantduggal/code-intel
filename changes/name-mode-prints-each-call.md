Fixed

- **`code-intel sites --name price` prints the lines that call or decorate with a `price`.** It said "3 lines in <module>, sum_up" without file or number,
  and then "every hit is listed above". Each line stands under the symbol that it reaches now. Where a section is cut, the last line says how many
  hits are not listed and which `--limit` lists them.
