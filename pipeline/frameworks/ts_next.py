"""Next.js: routes from the file system (``pages/`` and ``app/``), and the exports Next.js itself calls.

An app is a directory with a ``next.config.*`` or a ``package.json`` that depends on ``next``; its routers are
``pages/`` or ``src/pages/``, and ``app/`` or ``src/app/`` (the root one wins, as in Next.js).

- pages router: ``pages/orders/[id].tsx`` serves GET ``/orders/{id}`` (the default export renders it);
  ``pages/api/**`` are API routes taking every method. ``_app``, ``_document``, ``_error``, ``404`` and ``500``
  are not routes.
- app router: ``app/**/page.tsx`` serves GET; ``app/**/route.ts`` serves each HTTP verb it exports
  (``export async function GET``). Route groups ``(shop)`` and parallel slots ``@modal`` add no segment, private
  folders ``_lib`` are not routed, and intercepting routes ``(.)photo`` re-serve another route, so they are skipped.
- ``[id]``, ``[...slug]`` and ``[[...slug]]`` become ``{id}`` / ``{slug}``. ``basePath`` and i18n are not read yet.

Alive roots: page / layout / template / loading / error / not-found / default exports, route verb exports, data
and metadata functions (``getServerSideProps``, ``generateMetadata``, ``generateStaticParams``, ...), route
segment config, ``middleware`` and ``instrumentation`` hooks, metadata-file routes (``sitemap.ts``, ``icon.tsx``)
and the exported functions of ``"use server"`` modules (server actions, which forms call).
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath

from pipeline.docker_copies import copied_places
from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, ts_index
from pipeline.globs import Paths

_PAGE_EXT = (".tsx", ".ts", ".jsx", ".js")
_CONFIGS = ("next.config.js", "next.config.mjs", "next.config.ts", "next.config.cjs", "next.config.mts")
_VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
_PAGES_SPECIAL = {"_app", "_document", "_error", "404", "500", "_middleware"}
_APP_FILES = {"page", "layout", "template", "loading", "error", "global-error", "not-found", "default", "forbidden", "unauthorized"}
_METADATA_FILES = {"sitemap", "robots", "manifest", "icon", "apple-icon", "opengraph-image", "twitter-image"}
_TOP_FILES = {"middleware", "proxy", "instrumentation", "instrumentation-client", "mdx-components"}
_FRAMEWORK_EXPORTS = {
    "getServerSideProps",
    "getStaticProps",
    "getStaticPaths",
    "getInitialProps",
    "reportWebVitals",
    "generateMetadata",
    "generateStaticParams",
    "generateViewport",
    "generateImageMetadata",
    "generateSitemaps",
    "metadata",
    "viewport",
    "revalidate",
    "dynamic",
    "dynamicParams",
    "fetchCache",
    "runtime",
    "preferredRegion",
    "maxDuration",
    "experimental_ppr",
    "config",
    "middleware",
    "useMDXComponents",  # of mdx-components.tsx: https://nextjs.org/docs/app/api-reference/file-conventions/mdx-components
    "proxy",  # what middleware is called since Next.js 16: https://nextjs.org/docs/messages/middleware-to-proxy
    "register",
    "onRequestError",
    "size",
    "alt",
    "contentType",
}


class NextPlugin(BaseFrameworkPlugin):
    id = "nextjs"
    display_name = "Next.js"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return bool(self._apps(ctx))

    # -- apps and routers ----------------------------------------------------------------------------------

    def _apps(self, ctx: FrameworkCtx) -> dict[str, dict[str, str]]:
        """App directory (graph path, "" for a root) -> {"pages": dir, "app": dir} for the routers it has."""
        cached = ctx.__dict__.get("_next_apps")
        if cached is not None:
            return cached
        candidates: dict[str, set[str]] = {}
        for fp in _files(ctx).beginning_with(""):
            path = PurePosixPath(fp)
            parts = path.parts
            if path.stem in _TOP_FILES:  # an app whose pages are all MDX has no source file in its folders
                candidates.setdefault("/".join(parts[:-2] if parts[-2:-1] == ("src",) else parts[:-1]), set())
            for i, part in enumerate(parts[:-1]):
                if part in ("pages", "app"):
                    base = parts[: i - 1] if i >= 1 and parts[i - 1] == "src" else parts[:i]
                    candidates.setdefault("/".join(base), set()).add("/".join(parts[: i + 1]))
        out: dict[str, dict[str, str]] = {}
        for base, dirs in candidates.items():
            if not self._is_next_app(ctx, base):
                continue
            routers: dict[str, str] = {}
            for kind in ("pages", "app"):
                top, src = _join(base, kind), _join(base, f"src/{kind}")
                if top in dirs:
                    routers[kind] = top
                elif src in dirs:
                    routers[kind] = src
            out[base] = routers
        ctx.__dict__["_next_apps"] = out
        return out

    @staticmethod
    def _is_next_app(ctx: FrameworkCtx, base: str) -> bool:
        for name in _CONFIGS:
            if ctx.has_project_file(_join(base, name)):
                return True
        try:
            data = json.loads(ctx.project_file(_join(base, "package.json")) or "{}")
        except (OSError, ValueError):
            return False
        return any("next" in (data.get(k) or {}) for k in ("dependencies", "devDependencies", "peerDependencies"))

    def _route_files(self, ctx: FrameworkCtx) -> Iterable[tuple[str, str, str, str]]:
        """(file, router kind, URL path as declared, file stem) for every routed file of every app."""
        paths = _files(ctx)
        for routers in self._apps(ctx).values():
            for kind, rdir in routers.items():
                prefix = rdir + "/"
                for fp in paths.beginning_with(prefix):
                    if not fp.endswith(_PAGE_EXT):
                        continue
                    rel = PurePosixPath(fp[len(prefix) :])
                    stem = rel.name.rsplit(".", 1)[0]
                    segs = list(rel.parent.parts)
                    if kind == "pages":
                        if not segs and stem in _PAGES_SPECIAL:
                            yield fp, "pages-special", "", stem
                            continue
                        path = "/".join(segs + ([] if stem == "index" else [stem]))
                        yield fp, "pages", "/" + path, stem
                        continue
                    if any(s.startswith(("_", "(.")) for s in segs):
                        continue  # private folder; intercepting route
                    url = [s for s in segs if not (s.startswith("(") and s.endswith(")")) and not s.startswith("@")]
                    yield fp, "app", "/" + "/".join(url), stem

    # -- endpoints -----------------------------------------------------------------------------------------

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        idx = ts_index(ctx)
        for fp, kind, path, stem in self._route_files(ctx):
            canon = routes.canonical(path, "bracket")
            if kind == "pages":
                is_api = path == "/api" or path.startswith("/api/")
                handler = self._default_export(ctx, fp)
                yield EndpointHit(
                    "ANY" if is_api else "GET",
                    canon,
                    handler.id if handler else None,
                    fp,
                    handler.start_line if handler and handler.start_line else 1,
                    self.id,
                    {"raw_path": path, "router": "pages", "kind": "api" if is_api else "page"},
                )
            elif kind == "app" and stem == "page":
                handler = self._default_export(ctx, fp)
                yield EndpointHit(
                    "GET",
                    canon,
                    handler.id if handler else None,
                    fp,
                    handler.start_line if handler and handler.start_line else 1,
                    self.id,
                    {"raw_path": path, "router": "app", "kind": "page"},
                )
            elif kind == "app" and stem == "route":
                info = idx.module(fp)
                for verb in _VERBS:
                    if verb not in info.named_exports:
                        continue
                    handler = idx.symbol(fp, info.named_exports[verb])
                    yield EndpointHit(
                        verb,
                        canon,
                        handler.id if handler else None,
                        fp,
                        handler.start_line if handler and handler.start_line else 1,
                        self.id,
                        {"raw_path": path, "router": "app", "kind": "route"},
                    )

    def _default_export(self, ctx: FrameworkCtx, fp: str):
        local = ts_index(ctx).module(fp).default_export
        node = ctx.symbol(fp, local) if local else None
        if node is not None:
            return node
        # an anonymous default export (export default function () {...}): the parser marks its symbol
        marked = ctx.__dict__.get("_next_default_marked")
        if marked is None:
            marked = {}
            for sym in ctx.symbols_in((LANG,)):
                if (sym.metadata or {}).get("default_export"):
                    marked.setdefault(sym.file_path, sym)
            ctx.__dict__["_next_default_marked"] = marked
        return marked.get(fp)

    # -- alive ---------------------------------------------------------------------------------------------

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        idx = ts_index(ctx)

        def keep(fp: str, local: str | None, why: str) -> None:
            node = ctx.symbol(fp, local) if local else None
            if node is not None:
                roots.setdefault(node.id, f"alive_framework: {self.id}: {why}")

        copied = {
            f"{mount}{file}": {f"{mount}{place}" for place in places}
            for mount, root in ctx.roots
            for file, places in copied_places(root).items()
        }
        paths = _files(ctx)
        copied_to: dict[str, list[str]] = defaultdict(list)
        if copied:
            known = set(paths.beginning_with(""))
            for file in copied.keys() & known:
                for place in copied[file]:
                    copied_to[place].append(file)
        destinations = Paths(copied_to)
        for base, routers in self._apps(ctx).items():
            prefix = _join(base, "")
            here = paths.beginning_with(prefix)
            placed = destinations.beginning_with(prefix)
            if placed:
                here = sorted(set(here).union(file for place in placed for file in copied_to[place]))
            for fp in here:
                stem = self._called_by_place(fp, base, routers)
                if stem is None and fp in copied:
                    stem = next((s for place in sorted(copied[fp]) if (s := self._called_by_place(place, base, routers))), None)
                actions = fp.startswith(prefix) and self._use_server(ctx, fp)
                if stem is None and not actions:
                    continue  # nearly every file: its exports are not read
                info = idx.module(fp)
                if stem is not None:
                    dflt = self._default_export(ctx, fp)
                    if dflt is not None:
                        roots.setdefault(dflt.id, f"alive_framework: {self.id}: default export of {stem}")
                    for exported, local in info.named_exports.items():
                        if exported in _FRAMEWORK_EXPORTS or (stem == "route" and exported in _VERBS):
                            keep(fp, local, f"{exported} export of {stem}")
                if actions:
                    for local in info.named_exports.values():
                        keep(fp, local, 'server action (exported from a "use server" module)')
        return roots

    @staticmethod
    def _called_by_place(place: str, base: str, routers: Mapping[str, str]) -> str | None:
        """The name of a file that Next.js calls because of where it stands; None for any other."""
        if not place.startswith(_join(base, "")) or not place.endswith(_PAGE_EXT):
            return None
        stem = place.rpartition("/")[2].rsplit(".", 1)[0]
        below = place[len(_join(base, "")) :]
        top_level = "/" not in below or (below.startswith("src/") and below.count("/") == 1)
        called = (
            ("pages" in routers and place.startswith(routers["pages"] + "/"))
            or (
                "app" in routers
                and place.startswith(routers["app"] + "/")
                and (stem in _APP_FILES or stem in _METADATA_FILES or stem == "route")
            )
            or (top_level and stem in _TOP_FILES)
        )
        return stem if called and stem else None

    @staticmethod
    def _use_server(ctx: FrameworkCtx, fp: str) -> bool:
        src = ctx.source(fp)
        if src is None or b"use server" not in src[:200]:
            return False
        root = ts_index(ctx).tree(fp)
        first = root.named_children[0] if root is not None and root.named_children else None
        if first is None or first.type != "expression_statement" or not first.named_children:
            return False
        return tsast.string_value(first.named_children[0]) == "use server"


def _files(ctx: FrameworkCtx) -> Paths:
    paths = ctx.__dict__.get("_next_file_paths")
    if paths is None:
        paths = ctx.__dict__["_next_file_paths"] = Paths(ctx.files(LANG))
    return paths


def _join(base: str, rest: str) -> str:
    return f"{base}/{rest}" if base else rest
