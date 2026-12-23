Security

- **`code-intel review` sends no change that you hide from git in the folders that you name either, or behind a link.** It still read the
  file from the disk where it lies in packages of your project (`--site-packages`, `CODE_INTEL_SITE_PACKAGES`, a `.venv` that is
  tracked), where a link leads to it, one in a `--docs-root` folder or in the project, a new one too, and on a Mac where you type its
  folder in other letters. Now it reads what git holds there as well.
