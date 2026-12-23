Security

- **`code-intel docs` deletes only pages that it wrote, and writes only into the docs folder.** The list of its pages,
  `docs.json`, is a file of the repository, so its names are checked now: a page is deleted only with a name that `docs`
  gives, behind no link, and with the line that all its pages have. In the docs folder a file that is a link is replaced and
  never written through, and a linked `modules` folder is refused. A docs folder that a link takes out of the repository is
  refused too, unless `--out` names the place. Update if you run `code-intel docs` on repositories of people you do not know.
