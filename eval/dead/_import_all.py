"""Import every module of a package and print the ones that fail, as JSON. Runs under the FIXTURE's interpreter.

    python _import_all.py <repo root> <package dir> [<package dir> ...] [--django] [--modules=a.b,c.d]

Why a separate process per check: an import that fails after a deletion must not be masked by a module object
cached from an earlier import, and a fixture's import side effects must not touch the oracle's own process.
``__main__`` modules are skipped (importing them runs a program). With --django, settings are configured first
(every contrib app installed) so model modules can be imported; modules that fail on the pristine tree too
(optional deps such as GDAL or psycopg) are subtracted by the caller, so they never count against a deletion.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import warnings


def modules(root: str, package_dir: str) -> list[str]:
    base = os.path.join(root, package_dir)
    prefix_parts = package_dir.split("/")
    # the import name drops a src/ or lib/ layout prefix: "src/click" -> "click"
    if prefix_parts[0] in ("src", "lib") and len(prefix_parts) > 1:
        prefix_parts = prefix_parts[1:]
    out = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__" and not d.startswith("."))
        rel = os.path.relpath(dirpath, base)
        parts = prefix_parts + ([] if rel == "." else rel.split(os.sep))
        if "__init__.py" not in filenames and rel != ".":
            continue
        for fn in sorted(filenames):
            if not fn.endswith(".py") or fn == "__main__.py":
                continue
            stem = fn[:-3]
            out.append(".".join(parts if stem == "__init__" else [*parts, stem]))
    return out


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    root, package_dirs = args[0], args[1:]
    if "--django" in sys.argv:
        import django  # pyright: ignore[reportMissingImports]  # run inside the Django fixture's venv only
        from django.conf import settings  # pyright: ignore[reportMissingImports]

        settings.configure(
            INSTALLED_APPS=[
                "django.contrib.admin",
                "django.contrib.admindocs",
                "django.contrib.auth",
                "django.contrib.contenttypes",
                "django.contrib.flatpages",
                "django.contrib.humanize",
                "django.contrib.messages",
                "django.contrib.redirects",
                "django.contrib.sessions",
                "django.contrib.sitemaps",
                "django.contrib.sites",
                "django.contrib.staticfiles",
                "django.contrib.syndication",
            ],
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
            USE_TZ=True,
        )
        django.setup()
    warnings.simplefilter("ignore")
    failed: dict[str, str] = {}
    only = next((a.split("=", 1)[1].split(",") for a in sys.argv if a.startswith("--modules=")), None)
    wanted = [m for d in package_dirs for m in modules(root, d)]
    if only is not None:
        wanted = [m for m in wanted if m in set(only)]
    for mod in wanted:
        try:
            importlib.import_module(mod)
        except BaseException as exc:  # noqa: BLE001 - SystemExit / KeyboardInterrupt from module bodies count too
            failed[mod] = f"{type(exc).__name__}: {str(exc)[:200]}"
    print(json.dumps({"failed": failed}))


if __name__ == "__main__":
    main()
