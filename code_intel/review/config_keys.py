"""Config-key facts: where else a configuration key that a changed line reads or defaults is defined or read.

A key's readers and definitions are spread over code, settings classes, config files (YAML, TOML, INI, JSON), env
examples, Dockerfiles and docs, and a call graph links none of them. When a changed line reads a key (``os.environ``,
``getenv``, ``settings.X``, ``config["x"]``, ``….get("x", default)``), this lists every other place in the head tree
where the key appears, with the default or value each one gives. That is information, and no claim: a receiver is known by its name.

One thing is claimed: a key that a config file, an example or a doc still names, and that no code reads any more. The patterns below know a few
ways to read one, so they prove nothing about all code. The word does: it stands in no code of the project, of any language, but where a settings
class defines it. A test keeps no key alive, and is none that lost one. Keys are matched
case-insensitively (``API_TIMEOUT`` in an env file is ``api_timeout`` on a settings class); a key that shows up in
more than ``GENERIC_SHARE`` of the repository's files is too common a word to say anything and is left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.review.checks import is_test_path
from code_intel.review.model import Evidence, Finding
from code_intel.review.word_search import lines_matching

if TYPE_CHECKING:
    from code_intel.review.checks import Context
    from code_intel.review.snapshot import Snapshot

GENERIC_SHARE = 0.05  # a key in more than this share of the files (and more than 20 of them) is a common word
MAX_SITES = 8  # sites shown per key; the rest are counted
_MAX_BYTES = 512_000  # a file larger than this is data, not configuration

_KEY = r"[A-Za-z_][A-Za-z0-9_.\-]*"
_STR = rf"""(?P<q>['"])(?P<key>{_KEY})(?P=q)"""
_DEFAULT = r"(?:\s*,\s*(?P<default>[^()\n]*?))?\s*\)"
# a receiver named like configuration: settings, config, conf, cfg, options, opts, env, environ (any prefix)
_RECV = r"(?:[A-Za-z_]\w*\.)*(?P<recv>[A-Za-z_]*(?:settings|config|conf|cfg|options|opts|environ|env))"
_READS = (
    ("env", re.compile(rf"\b(?:os\.)?environ\s*\.\s*(?:get|setdefault|pop)\s*\(\s*{_STR}{_DEFAULT}")),
    ("env", re.compile(rf"\b(?:os\.)?environ\s*\[\s*{_STR}\s*\]")),
    ("env", re.compile(rf"\b(?:os\.)?getenv\s*\(\s*{_STR}{_DEFAULT}")),
    ("setting", re.compile(rf"\b{_RECV}\s*\.\s*(?:get|setdefault|pop)\s*\(\s*{_STR}{_DEFAULT}", re.IGNORECASE)),
    ("setting", re.compile(rf"\b{_RECV}\s*\[\s*{_STR}\s*\]", re.IGNORECASE)),
)
# settings.X / config.x: an attribute, matched on the line with its strings and comments blanked out
_ATTR = re.compile(rf"\b{_RECV}\s*\.\s*(?P<key>[A-Za-z_]\w*)\b(?!\s*[(.])", re.IGNORECASE)
_STRING_OR_COMMENT = re.compile(r"""("[^"\\]*(?:\\.[^"\\]*)*"|'[^'\\]*(?:\\.[^'\\]*)*'|#.*$)""")
_NOT_KEYS = {"get", "setdefault", "pop", "items", "keys", "values", "update", "copy", "environ", "path", "name"}

# where a key is defined or set, by file type: (kind, pattern with {k} for the escaped key; a "value" group if any)
_SETS = {
    "yaml": r"^\s*-?\s*['\"]?{k}['\"]?\s*[:=]\s*(?P<value>.*)$",  # ``- KEY=1``: a list of variables, as docker compose has them
    "toml": r"^\s*['\"]?{k}['\"]?\s*[=:]\s*(?P<value>.*)$",
    "json": r"['\"]{k}['\"]\s*:\s*(?P<value>[^,}}\n]*)",
    "env": r"^\s*(?:export\s+)?{k}\s*=\s*(?P<value>.*)$",
    "docker": r"^\s*(?:ENV|ARG)\s+{k}(?:[\s=]+(?P<value>.*))?$",
}
_TYPE_OF_SUFFIX = {
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "toml",
    ".cfg": "toml",
    ".conf": "toml",
    ".properties": "toml",
    ".json": "json",
    ".md": "doc",
    ".rst": "doc",
    ".txt": "doc",
    ".adoc": "doc",
}


@dataclass(frozen=True)
class KeyUse:
    """One read of a configuration key on one line."""

    key: str
    kind: str  # env | setting
    default: str | None  # the default the read gives, as written; None: no default
    attr: bool = False  # read as an attribute (settings.x): a configuration key only if one is defined that way


@dataclass(frozen=True)
class Site:
    """One other place a key appears."""

    path: str
    line: int
    role: str  # read | defined | set | named | documented
    value: str | None  # the default (read, defined) or value (set) given there, as written
    text: str


def reads(line: str) -> list[KeyUse]:
    """The configuration keys a line of Python reads, with their defaults."""
    found: dict[str, KeyUse] = {}
    for kind, pattern in _READS:
        for m in pattern.finditer(line):
            key = m.group("key")
            if key.lower() in _NOT_KEYS or key in found:
                continue
            default = (m.groupdict().get("default") or "").strip() or None
            found[key] = KeyUse(key, kind, default)
    code = _STRING_OR_COMMENT.sub(lambda m: " " * len(m.group(0)), line)
    for m in _ATTR.finditer(code):
        key = m.group("key")
        if key.lower() not in _NOT_KEYS and key not in found:
            found[key] = KeyUse(key, "setting", None, attr=True)
    return list(found.values())


def file_type(path: str) -> str | None:
    """The kind of file *path* is for key matching: python, yaml, toml, json, env, docker, doc; None to skip it."""
    p = PurePosixPath(path)
    name = p.name.lower()
    if p.suffix == ".py":
        return "python"
    if name.startswith(".env") or name.endswith(".env") or name in ("env.example", "env.sample", "env.template"):
        return "env"
    if name.startswith("dockerfile") or name.endswith(".dockerfile"):
        return "docker"
    return _TYPE_OF_SUFFIX.get(p.suffix.lower())


def find_sites(snap: Snapshot, keys: set[str]) -> dict[str, list[Site]]:
    """Every place in *snap* where one of *keys* is read, defined, set, named or documented (case-insensitive). Every
    spelling asked for gets the sites of its key, whatever the order of *keys*."""
    sites: dict[str, list[Site]] = {k: [] for k in keys}
    if not keys:
        return sites
    any_key = re.compile("|".join(rf"(?<![\w.-]){re.escape(k)}(?![\w-])" for k in sorted(keys, key=len, reverse=True)), re.IGNORECASE)
    canon: dict[str, list[str]] = {}
    for k in sorted(keys):
        canon.setdefault(k.lower(), []).append(k)
    for path, kind, lines in _candidates(snap, set(canon)):
        for key, site in _file_sites(kind, path, lines, any_key, canon):
            sites[key].append(site)
    return {k: sorted(v, key=lambda s: (_ROLE_ORDER[s.role], s.path, s.line)) for k, v in sites.items()}


# the order sites are shown in: what defines or sets the key first, prose last
_ROLE_ORDER = {"defined": 0, "set": 1, "read": 2, "named": 3, "documented": 4}


def _file_sites(kind: str, path: str, lines: list[str], any_key: re.Pattern[str], canon: dict[str, list[str]]) -> list[tuple[str, Site]]:
    """(key, site) for each line of one file that mentions a key, one site per line and spelling asked for."""
    out: list[tuple[str, Site]] = []
    for i, text in enumerate(lines, 1):
        for key in sorted({k for m in any_key.finditer(text) for k in canon[m.group(0).lower()]}):
            site = _site(kind, path, i, text, key, _class_at(lines, i) if kind == "python" else "")
            if site:
                out.append((key, site))
    return out


def _candidates(snap: Snapshot, lowered: set[str]) -> list[tuple[str, str, list[str]]]:
    """(path, kind, lines) of the searchable files that contain a key at all: a substring test, so the line-by-line
    matching only runs on the few files that can hold a site."""
    out = []
    for path in snap.files:
        kind = "python" if snap.is_python(path) else file_type(path)
        lines = _text(snap, path) if kind else []
        low = "\n".join(lines).lower()
        if kind and any(k in low for k in lowered):
            out.append((path, kind, lines))
    return out


def _text(snap: Snapshot, path: str) -> list[str]:
    try:
        lines = snap.lines(path)
    except (OSError, ValueError):
        return []
    return lines if sum(len(x) for x in lines) <= _MAX_BYTES else []


def _site(kind: str, path: str, line: int, text: str, key: str, cls: str) -> Site | None:
    """What *key* is doing on this line, or None when it is just a word."""
    if kind == "python":
        return _python_site(path, line, text, key, cls)
    if kind == "doc":
        return Site(path, line, "documented", None, text.strip()) if _identifier_like(key) else None
    m = re.search(_SETS[kind].format(k=re.escape(key)), text, re.IGNORECASE)
    if m:
        return Site(path, line, "set", (m.group("value") or "").strip() or None, text.strip())
    return None


def _assigned(text: str, key: str) -> bool:
    """Whether *text* assigns *key* into a mapping (``os.environ["KEY"] = ...``): a set, not a read."""
    return re.search(rf"""['"]{re.escape(key)}['"]\s*\]\s*=[^=]""", text) is not None


def _python_site(path: str, line: int, text: str, key: str, cls: str) -> Site | None:
    for use in reads(text):
        if use.key.lower() == key.lower():
            return Site(path, line, "set" if _assigned(text, use.key) else "read", use.default, text.strip())
    field = re.match(rf"^(?P<indent>\s*){re.escape(key)}\s*(?::[^=]+)?=\s*(?P<value>.+)$", text, re.IGNORECASE)
    if field and (_settings_like(cls) if field.group("indent") else _settings_file(path)):
        return Site(path, line, "defined", field.group("value").strip(), text.strip())
    if _identifier_like(key) and re.search(rf"""['"]{re.escape(key)}['"]""", text, re.IGNORECASE):
        return Site(path, line, "named", None, text.strip())
    return None


def _class_at(lines: list[str], line: int) -> str:
    """The name of the class whose body holds *line* (by indentation), or ""."""
    indent = len(lines[line - 1]) - len(lines[line - 1].lstrip())
    for text in reversed(lines[: line - 1]):
        stripped = text.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        own = len(text) - len(stripped)
        if own < indent:
            m = re.match(r"class\s+(\w+)", stripped)
            if m:
                return m.group(1)
            indent = own
            if own == 0:
                return ""
    return ""


def _settings_file(path: str) -> bool:
    """A module whose name says it holds settings: settings.py, config.py, global_settings.py, conf/defaults.py, ..."""
    return bool(re.search(r"(?i)(settings|config|conf|defaults)[^/]*\.py$|/(conf|config|settings)/", path))


def _settings_like(cls: str) -> bool:
    return bool(re.search(r"(?i)(settings|config|conf|options|env)$", cls))


def _identifier_like(key: str) -> bool:
    """A key that cannot be an ordinary word in prose: it has an underscore, a dot, a dash or capitals."""
    return len(key) >= 4 and bool(re.search(r"[_.\-]|[A-Z]", key))


@dataclass(frozen=True)
class _Use:
    path: str
    line: int
    text: str
    use: KeyUse


def check_config_keys(ctx: Context) -> list[Finding]:
    """For each configuration key a changed line reads: where else the key is read, defined, set or documented; and each key that lost its last
    reader, while something still names it."""
    added, removed = _uses(ctx.head, ctx.added_by_file), _uses(ctx.base, ctx.removed_by_file)
    sites = _common_words_out(find_sites(ctx.head, {u.use.key for u in added + removed}), len(ctx.head.files))
    added, removed = _configured(added, sites), _configured(removed, sites)
    return _dropped_keys(ctx, removed, sites) + _new_reads(ctx, removed, added, sites)


def _dropped_keys(ctx: Context, removed: list[_Use], sites: dict[str, list[Site]]) -> list[Finding]:
    """A key that a line of code read and that no code has any more, while a config file, an example or a doc still names it."""
    lost: dict[str, tuple[_Use, list[Site]]] = {}
    for old in removed:
        word = _word(old.use, sites)
        named = [
            s
            for s in sites.get(old.use.key, [])
            if s.role in ("set", "documented") and not is_test_path(s.path) and word.search(ctx.head.line(s.path, s.line))
        ]
        if named and old.use.key not in lost and not is_test_path(old.path):
            lost[old.use.key] = old, named
    left = _in_code(ctx.head, [old.use for old, _ in lost.values()], sites)
    return [_dropped(ctx, old, named) for key, (old, named) in lost.items() if key not in left]


def _in_code(snap: Snapshot, uses: list[KeyUse], sites: dict[str, list[Site]]) -> set[str]:
    """Which of these keys stand as a word in code, tests left out: in every file that is no configuration and no prose, whatever its language,
    but where a settings class defines the key. In a configuration file ``$KEY`` reads one. So does code that puts the names of its variables
    together from a word that they begin with, or hands it to a library that does (:func:`_begins`)."""
    words = {}
    for use in uses:
        defined = {(s.path, s.line) for s in sites.get(use.key, []) if s.role == "defined"}
        words[use.key] = _word(use, sites), _begins(use), defined
    if not words or snap.repo is None:
        return set(words)
    found = set()
    parts = {part for use in uses for part in _beginnings(use)}
    asked = {*(use.key for use in uses), *(written for part in parts for written in (f"{part}_", f'"{part}"', f"'{part}'"))}
    for path, line, text in lines_matching(
        snap.repo, snap.sha, ["-w", "-i", "-F", *(part for word in sorted(asked) for part in ("-e", word))]
    ):
        is_code = snap.is_python(path) or file_type(path) is None
        for key, (word, begins, defined) in words.items():
            if key not in found and (path, line) not in defined and not is_test_path(path):
                if (word.search(text) or begins.search(text)) if is_code else _is_read_there(text, key):
                    found.add(key)
    return found


def _word(use: KeyUse, sites: dict[str, list[Site]]) -> re.Pattern[str]:
    """The key as a word of its own. A variable of the environment has its letters as they are, unless a settings class has a field for it: that
    one is written in small letters, too."""
    any_case = re.IGNORECASE if use.kind != "env" or any(s.role == "defined" for s in sites.get(use.key, [])) else 0
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(use.key)}(?![A-Za-z0-9_])", any_case)


def _begins(use: KeyUse) -> re.Pattern[str]:
    """A word that the key begins with, in any letters: ``os.environ[f"SHOP_{name}"]``, ``env_prefix="shop_"``. Without its last sign it can be
    any other word, and is one of these only where it is handed over as a prefix: ``auto_envvar_prefix="SHOP"``."""
    parts = "|".join(map(re.escape, _beginnings(use)))
    if not parts:
        return re.compile(r"(?!)")
    return re.compile(rf"(?<![A-Za-z0-9_])(?:{parts})_(?![A-Za-z0-9_])|prefix\w*['\"]?\s*[:=(]\s*(['\"])(?:{parts})\1", re.IGNORECASE)


def _beginnings(use: KeyUse) -> list[str]:
    """What a key can be put together from: ``SHOP`` and ``SHOP_API`` of ``SHOP_API_TIMEOUT``."""
    return [use.key[: m.start()] for m in re.finditer("_", use.key.rstrip("_")) if m.start()]


def _is_read_there(text: str, key: str) -> bool:
    """Whether a line of a configuration file reads the key, ``run: serve --port ${PORT}``, and does not only hand it on: ``PORT: ${PORT:-80}``."""
    sets_it = re.match(rf"\s*-?\s*['\"]?{re.escape(key)}['\"]?\s*[:=]", text) is not None
    return not sets_it and re.search(rf"\$\{{?{re.escape(key)}(?![A-Za-z0-9_])", text) is not None


def _new_reads(ctx: Context, removed: list[_Use], added: list[_Use], sites: dict[str, list[Site]]) -> list[Finding]:
    """A key a changed line reads anew, or with another default: where else it lives."""
    skip = set[str]()
    before = {(u.path, u.use.key): u.use.default for u in removed}
    out: list[Finding] = []
    for new in added:
        key = new.use.key
        if key in skip or key not in sites:
            continue
        skip.add(key)
        elsewhere = [s for s in sites[key] if (s.path, s.line) != (new.path, new.line)]
        finding = _read(ctx, new, elsewhere, before.get((new.path, key), _NEW))
        if finding:
            out.append(finding)
    return out


def _configured(uses: list[_Use], sites: dict[str, list[Site]]) -> list[_Use]:
    """Drop attribute reads (``x.settings.parent``) of keys nothing defines as configuration: a lowercase attribute is a
    key only when a settings class or a config file defines or sets it (an uppercase one, ``settings.DEBUG``, always)."""

    def configured(u: _Use) -> bool:
        return not u.use.attr or u.use.key.isupper() or any(s.role in ("defined", "set") for s in sites.get(u.use.key, []))

    return [u for u in uses if configured(u)]


def _uses(snap: Snapshot, changed: dict[str, set[int]]) -> list[_Use]:
    out = []
    for path, lines in sorted(changed.items()):
        if not snap.is_python(path):
            continue
        for n in sorted(lines):
            text = snap.line(path, n)
            out += [_Use(path, n, text, use) for use in reads(text) if not _assigned(text, use.key)]
    return out


def _common_words_out(sites: dict[str, list[Site]], files: int) -> dict[str, list[Site]]:
    """Drop the keys that appear in so many files that they are ordinary words in this repository."""
    limit = max(20, int(files * GENERIC_SHARE))
    return {k: v for k, v in sites.items() if len({s.path for s in v}) <= limit}


def _dropped(ctx: Context, old: _Use, still: list[Site]) -> Finding:
    key = old.use.key
    finding = _finding(
        ctx,
        old,
        "warning",
        0.6,
        still,
        side="LEFT",
        title=f"No code reads `{key}` any more, but {_where(still)} still set or name it",
        message=f"The change removes the last line of code that has `{key}`. A deployment that sets it, or a reader of the docs, "
        f"expects it to do something.",
        suggestion=f"Remove `{key}` from those files too, or keep a reader.",
        facts={"dropped": True},
    )
    finding.symbol = ""  # the reader is gone; the symbol that held it may be too
    return finding


_NEW = "<new>"  # the key was not read on a removed line of the same file


def _read(ctx: Context, new: _Use, elsewhere: list[Site], was: str | None) -> Finding | None:
    key, default = new.use.key, new.use.default
    if not elsewhere or (was != _NEW and was == default):
        return None  # nothing else to show for the key, or the line changed and the key and its default did not
    return _finding(
        ctx,
        new,
        "info",
        0.4,
        elsewhere,
        title=f"`{key}` ({new.use.kind}): {_where(elsewhere)}",
        message=f"Where else `{key}` is read, defined, set or documented, for checking that this read agrees.",
        suggestion="",
        facts={"default_before": None if was == _NEW else was},
    )


def _finding(
    ctx: Context,
    at: _Use,
    severity: str,
    confidence: float,
    sites: list[Site],
    *,
    title: str,
    message: str,
    suggestion: str,
    facts: dict[str, object],
    side: str = "RIGHT",
) -> Finding:
    ev = [
        Evidence(
            s.path,
            s.line,
            f"{s.role}" + (f" = {s.value}" if s.value else ""),
            s.text[:160],
            "RIGHT",
            f"config key `{at.use.key}`",
            ctx.in_diff(s.path, s.line),
        )
        for s in sites[:MAX_SITES]
    ]
    roles: dict[str, int] = {}
    for s in sites:
        roles[s.role] = roles.get(s.role, 0) + 1
    return Finding(
        rule="config-key",
        severity=severity,
        confidence=confidence,
        title=title,
        message=message,
        path=at.path,
        line=at.line,
        side=side,
        symbol=_symbol_at(ctx, at.path, at.line) if side == "RIGHT" else "",
        evidence=ev,
        suggestion=suggestion,
        facts={
            "key": at.use.key,
            "kind": at.use.kind,
            "default": at.use.default,
            "sites": roles,
            "more_sites": max(0, len(sites) - MAX_SITES),
            **facts,
        },
    )


def _where(sites: list[Site]) -> str:
    """'settings.py:12 (defined), .env.example:3 (set) and 2 more' for a title."""
    shown = [f"{s.path}:{s.line} ({s.role})" for s in sites[:3]]
    more = f" and {len(sites) - 3} more" if len(sites) > 3 else ""
    return ", ".join(shown) + more if shown else "nothing else"


def _symbol_at(ctx: Context, path: str, line: int) -> str:
    """The innermost function, method or class of the head graph whose body holds *line*, or ""."""
    best, size = "", 1 << 30
    for sid, n in ctx.hix.symbols.items():
        if n.file_path != path or n.start_line is None:
            continue
        a, b = n.start_line, n.end_line or n.start_line
        if a <= line <= b and b - a < size:
            best, size = sid, b - a
    return best
