"""Run one review test in a fresh, offline Linux container. There is no host runner.

The operator supplies a trusted local image with the project's dependencies already
installed. Only a tar stream goes into the worker. The Docker client and Git run
on the host, so use a trusted local clone and never run Git filters from the tree.
"""

from __future__ import annotations

import io
import math
import os
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from bisect import bisect_left
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import IO, BinaryIO

from code_intel.advanced.gitutil import git_env
from code_intel.review.snapshot import hidden_files
from code_intel.review.sources import WORKTREE, as_lines, stored

if os.name == "posix":
    import pwd

_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_ID = re.compile(r"[0-9a-f]{64}")
_MAX_OUTPUT = 256 * 1024
_MAX_INPUT = 128 * 1024 * 1024
_MAX_FILES = 50_000
_MAX_SECONDS = 60
PAIRED_SECONDS = 4 * _MAX_SECONDS  # base and head, twice each
_CLEAN_SECONDS = 5
_NAME = re.compile(r"code-intel-test-[0-9a-f]{32}")
_OWNER = "owner=code-intel-review"
_EXPIRES = "code-intel.expires"


def _client(platform: str) -> list[str]:
    if platform == "darwin":
        home = pwd.getpwuid(os.getuid()).pw_dir
        return ["/Applications/Docker.app/Contents/Resources/bin/docker", f"--host=unix://{home}/.docker/run/docker.sock"]
    return ["docker", "--host=unix:///var/run/docker.sock"]


_CLIENT = _client(sys.platform)
_REQUIRED = (
    "--rm",
    "--init",
    f"--label={_OWNER}",
    "--pull=never",
    "--network=none",
    "--read-only",
    "--user=65534:65534",
    "--cap-drop=ALL",
    "--security-opt=no-new-privileges",
    "--security-opt=seccomp=builtin",
    "--pids-limit=128",
    "--memory=2g",
    "--memory-swap=2g",
    "--cpus=1",
    "--no-healthcheck",
    "--log-driver=none",
    # Go and Rust execute their freshly compiled tests inside this private scratch space.
    "--tmpfs=/tmp:rw,nosuid,nodev,exec,size=1g,mode=1777",
    "--tmpfs=/dev/shm:ro,nosuid,nodev,noexec,size=1m",
    "--workdir=/tmp",
    "--ulimit=fsize=268435456:268435456",
    "--ulimit=nofile=1024:1024",
    "--ulimit=core=0:0",
)
_LIMITS = _REQUIRED
# Linux may expose down tunnel devices even with --network=none. Check IFF_UP
# and IFF_LOOPBACK, and reject any route away from the namespace's loopback.
_NETWORK = """
test -d /sys/class/net/lo
for device in /sys/class/net/*; do
    test -d "$device" || continue
    flags=$(cat "$device/flags")
    case "$flags" in 0x?*) ;; *) exit 78 ;; esac
    if test "$device" = /sys/class/net/lo; then
        test "$((flags & 8))" -eq 8
    elif test "$((flags & 1))" -ne 0; then
        echo 'worker refused: active non-loopback interface' >&2
        exit 78
    fi
done
awk 'NR==1 && $1=="Iface" {next} $1!="lo" {exit 1} END {if (!NR) exit 1}' /proc/net/route
awk 'NF!=10 || $NF!="lo" {exit 1}' /proc/net/ipv6_route
"""
_SECURITY = """
awk '
    $1 == "Seccomp:" && $2 == "2" { filter_active = 1 }
    $1 == "NoNewPrivs:" && $2 == "1" { no_new_privs = 1 }
    $1 ~ /^Cap.*:$/ {
        if ($2 !~ /^0+$/) bad = 1
        empty[$1] = 1
    }
    END {
        if (!filter_active || !no_new_privs || bad || !empty["CapInh:"] || !empty["CapPrm:"] ||
            !empty["CapEff:"] || !empty["CapBnd:"] || !empty["CapAmb:"]) exit 78
    }
' /proc/self/status
"""
# Only the trusted image can provide this seed. Copy into the new tmpfs before reading project files.
_GO_CACHE = """
if [ -d /opt/code-intel/go-build ]; then
    export GOCACHE=/tmp/go-build
    cp -R /opt/code-intel/go-build "$GOCACHE"
fi
"""
# Require working cgroup v2 limits before unpacking. All argv after the script is data.
_ENTRY = (
    """
check() {
    if [ "$2" != "$3" ]; then
        echo "worker refused: $1 expected $3, found $2" >&2
        exit 78
    fi
}
check memory.max "$(cat /sys/fs/cgroup/memory.max)" 2147483648
check memory.swap.max "$(cat /sys/fs/cgroup/memory.swap.max)" 0
check pids.max "$(cat /sys/fs/cgroup/pids.max)" 128
check cpu.max "$(cat /sys/fs/cgroup/cpu.max)" "100000 100000"
check uid "$(id -u)" 65534
"""
    + _SECURITY
    + _NETWORK
    + _GO_CACHE
    + """
mkdir /tmp/home /tmp/review
cd /tmp/review
tar -xf -
echo code-intel-worker-ready
exec "$@"
"""
)


class Unavailable(RuntimeError):
    """No usable result. Messages can be published, unlike raw subprocess errors."""


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise Unavailable("the test budget ran out of time")
    return seconds


def _safe(path: str) -> bool:
    p = PurePosixPath(path)
    return (
        bool(p.parts)
        and str(p) == path
        and not p.is_absolute()
        and not {"..", ".git"}.intersection(p.parts)
        and "\\" not in path
        and path.isprintable()
    )


def _git(repo: Path, deadline: float, *args: str, data: bytes = b"") -> bytes:
    clean = git_env()
    env = {key: clean[key] for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS", "LC_ALL")}
    env.update(PATH=os.defpath + ":/usr/local/bin:/opt/homebrew/bin", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1")
    if args[0] == "ls-tree":
        code, listing = _capture(["git", *args], env, None, deadline, tree=True, cwd=repo)
        if code or not listing.endswith(b"\0"):
            raise Unavailable("could not read the complete committed file listing")
        return listing
    return subprocess.run(
        ["git", *args], cwd=repo, env=env, input=data, capture_output=True, timeout=_remaining(deadline), check=True
    ).stdout


def missing_input(omitted: dict[str, str], path: str) -> str:
    """Name a required path which the worker cannot supply, including a child of an omitted directory."""
    for missing, kind in omitted.items():
        if path == missing or path.startswith(missing + "/"):
            return f"could not run: {kind} {missing} left out"
    return ""


def _directory(path: str, entries: list[str]) -> bool:
    """Git lists leaves. A packed directory has a descendant in the sorted index."""
    prefix = path + "/"
    i = bisect_left(entries, prefix)
    return i < len(entries) and entries[i].startswith(prefix)


def _internal(path: str, target: str, files: list[str]) -> bool:
    """Walk a relative POSIX target against regular members only. Never resolve it on the host."""
    if not target or target.startswith("/") or not target.isprintable() or "\\" in target:
        return False
    current = path.rpartition("/")[0]
    parts = target.split("/")
    for n, part in enumerate(parts):
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return False
            current = current.rpartition("/")[0]
            continue
        current = f"{current}/{part}" if current else part
        if n == len(parts) - 1:
            i = bisect_left(files, current)
            if i < len(files) and files[i] == current:
                return True
        # Reject missing intermediates and link chains, even before a later "..".
        if not _directory(current, files):
            return False
    return bool(current) and not path.startswith(current + "/") and _directory(current, files)


class _Source:
    """One immutable Git tree per side per review. Regular files first, then the test, then links."""

    def __init__(self, repo: Path, sha: str, deadline: float, working_files: list[str] | None = None):
        self.repo, self.sha, self.deadline = repo, sha, deadline
        self.working_files = working_files
        self.omitted: dict[str, str] = {}
        self.entries: set[str] = set()
        self.links: list[bytes] = []
        self.files: dict[str, tuple[int, int]] = {}

    def __enter__(self) -> _Source:
        self.file = tempfile.TemporaryFile()
        try:
            if self.sha == WORKTREE and self.working_files is not None:
                self._pack_worktree(self.working_files)
            elif _SHA.fullmatch(self.sha):
                self._pack()
            else:
                raise Unavailable("need a pinned commit or the reviewed working tree")
        except BaseException:
            self.file.close()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self.file.close()

    def _pack_worktree(self, files: list[str]) -> None:
        """Freeze the same file list used by SnapshotBuilder. Never traverse a link on the host."""
        if os.name != "posix" or len(files) > _MAX_FILES:
            raise Unavailable("the working copy needs a Unix host and a tree within the file limit")
        total = 0
        links = {}
        hidden = hidden_files(self.repo)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        root = os.open(self.repo, flags)
        try:
            with tarfile.open(fileobj=self.file, mode="w") as tar:
                for path in files:
                    _remaining(self.deadline)
                    if not _safe(path) or path in self.entries:
                        raise Unavailable("unsupported path in the working copy")
                    self.entries.add(path)
                    with ExitStack() as handles:
                        parent = root
                        *dirs, leaf = PurePosixPath(path).parts
                        for part in dirs:
                            parent = os.open(part, flags, dir_fd=parent)
                            handles.callback(os.close, parent)
                        mode = os.stat(leaf, dir_fd=parent, follow_symlinks=False).st_mode
                        if stat.S_ISLNK(mode):
                            links[path] = os.readlink(leaf, dir_fd=parent)
                            continue
                        if not stat.S_ISREG(mode):
                            raise Unavailable("the working copy needs regular files")
                        if path in hidden:  # what a test prints is read by the model
                            held = stored(self.repo, path)
                            if held is None or total + len(held) > _MAX_INPUT:
                                raise Unavailable("the working copy needs what git holds of each file, within the test input budget")
                            total += len(held)
                            self._add(tar, path, mode, io.BytesIO(held), len(held))
                            continue
                        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                        src = handles.enter_context(os.fdopen(fd, "rb"))
                        before = os.fstat(fd)
                        total += before.st_size
                        if not stat.S_ISREG(before.st_mode) or total > _MAX_INPUT:
                            raise Unavailable("the working copy needs regular files within the test input budget")
                        self._add(tar, path, before.st_mode, src, before.st_size)
                        after = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
                        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
                            raise Unavailable("the working copy changed while preparing tests")
                self.offset = tar.offset
            regular = sorted(self.files)
            for path, target in links.items():
                self._link(path, target, regular)
        finally:
            os.close(root)

    def _add(self, tar: tarfile.TarFile, path: str, mode: int, src: IO[bytes], size: int) -> None:
        info = tarfile.TarInfo(path)
        info.size, info.mode = size, mode & 0o777
        tar.addfile(info, src)
        self.files[path] = (tar.offset - ((size + 511) // 512) * 512, size)

    def _link(self, path: str, target: str, regular: list[str]) -> None:
        if _internal(path, target, regular):
            info = tarfile.TarInfo(path)
            info.type, info.linkname = tarfile.SYMTYPE, target
            self.links.append(info.tobuf())
        else:
            self.omitted[path] = "link"

    def _pack(self) -> None:
        tree = _git(self.repo, self.deadline, "ls-tree", "-lrz", "--full-tree", self.sha, "--")
        blobs = []
        total = 0
        for number, item in enumerate(tree.rstrip(b"\0").split(b"\0"), 1):
            meta, raw = item.split(b"\t", 1)
            mode, kind, oid, length = meta.split()
            path = raw.decode()
            if not _safe(path) or path in self.entries or number > _MAX_FILES:
                raise Unavailable("unsupported path or too many entries for a test")
            self.entries.add(path)
            # Git tree modes. A gitlink names a commit in another repository. Never fetch it.
            if (mode, kind) == (b"160000", b"commit"):
                self.omitted[path] = "submodule"
                continue
            if kind != b"blob" or mode not in (b"100644", b"100755", b"120000"):
                raise Unavailable("unsupported Git entry in the test input")
            size = int(length)
            if mode == b"120000" and size >= 4096:  # Linux PATH_MAX includes the terminating NUL (linux/limits.h).
                self.omitted[path] = "link"
                continue
            total += size
            if total > _MAX_INPUT:
                raise Unavailable("the committed tree exceeds the test input budget")
            blobs.append((path, oid, size, mode))
        ordered = sorted(self.entries)
        if any(_directory(p, ordered) for p in ordered):
            raise Unavailable("a tracked entry cannot be a parent of another entry")
        regular = sorted(p for p, _, _, mode in blobs if mode != b"120000")
        request = b"".join(oid + b"\n" for _, oid, _, _ in blobs)
        stream = io.BytesIO(_git(self.repo, self.deadline, "cat-file", "--batch", data=request))
        with tarfile.open(fileobj=self.file, mode="w") as tar:
            for path, oid, size, mode in blobs:
                if stream.readline().split() != [oid, b"blob", str(size).encode()]:
                    raise Unavailable("a committed file is unavailable locally")
                if mode == b"120000":
                    # The symlink blob contains its target text. Its target file is never opened.
                    target = stream.read(size).decode(errors="surrogateescape")
                    self._link(path, target, regular)
                else:
                    info = tarfile.TarInfo(path)
                    info.size, info.mode = size, int(mode[-3:], 8)
                    tar.addfile(info, stream)
                    self.files[path] = (tar.offset - ((size + 511) // 512) * 512, size)
                if stream.read(1) != b"\n":
                    raise Unavailable("incomplete committed file")
            self.offset = tar.offset

    def text(self, path: str) -> str:
        offset, size = self.files.get(path, (0, 0))
        if not size or size > 2_000_000:
            return ""
        self.file.seek(offset)
        return self.file.read(size).decode(errors="replace")

    def packet(self, path: str, source: str) -> BinaryIO:
        if reason := missing_input(self.omitted, path):
            raise Unavailable(reason)
        if not _safe(path) or any(p == path or p.startswith(path + "/") or path.startswith(p + "/") for p in self.entries):
            raise Unavailable("the test needs a new file inside the project")
        self.file.seek(self.offset)
        data = source.encode()
        info = tarfile.TarInfo(path)
        info.size = len(data)
        self.file.write(info.tobuf())
        self.file.write(data)
        self.file.write(bytes(-len(data) % 512))
        self.file.writelines(self.links)
        self.file.write(bytes(1024))
        self.file.truncate()
        self.file.seek(0)
        return self.file


def _capture(
    cmd: list[str],
    env: dict[str, str],
    packet: BinaryIO | None,
    deadline: float,
    *,
    tree: bool = False,
    cwd: Path | None = None,
    local: bool = False,
) -> tuple[int, bytes]:
    """Check the file count as Git writes it, bounding both the listing and the worker's output."""
    _remaining(deadline)
    err = subprocess.DEVNULL if tree else subprocess.STDOUT
    with subprocess.Popen(
        cmd, cwd=cwd, env=env, stdin=packet or subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, start_new_session=local
    ) as proc:
        assert proc.stdout
        try:
            chunks = bytearray()
            entries = 0
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while selector.select(_remaining(deadline)):
                    part = os.read(proc.stdout.fileno(), 8192)
                    if not part:
                        return proc.wait(timeout=_remaining(deadline)), bytes(chunks)
                    chunks.extend(part)
                    if tree:
                        entries += part.count(b"\0")
                        if entries > _MAX_FILES or len(chunks) > 16 * 1024 * 1024:
                            raise Unavailable("too many files or an oversized file listing")
                    elif len(chunks) > _MAX_OUTPUT:
                        raise Unavailable("the test exceeded its output limit")
            raise Unavailable("the test exceeded its time limit")
        finally:
            if local and proc.returncode is None:
                # A child may still hold the capture pipe when the test runner times out.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.poll() is None:
                proc.kill()


def _start(cmd: list[str], env: dict[str, str], packet: BinaryIO, deadline: float) -> tuple[int, str]:
    code, output = _capture(cmd, env, packet, deadline)
    ready, _, body = output.partition(b"\n")
    if ready != b"code-intel-worker-ready":
        raise Unavailable("the test worker could not start or failed its isolation checks")
    return code, body.decode(errors="replace")


@dataclass(frozen=True)
class Sandbox:
    """A trusted dependency image for one base commit. No image disables execution."""

    image: str = ""
    base_sha: str = ""
    seconds: float = _MAX_SECONDS

    @contextmanager
    def open(self, repo: Path, base: str, head: str, *, working_files: list[str] | None = None) -> Iterator[_Worker]:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise Unavailable("configure a trusted local dependency image by immutable ID")
        working = head == WORKTREE and working_files is not None
        if not (_SHA.fullmatch(base) and (_SHA.fullmatch(head) or working)) or base != self.base_sha or base == head:
            raise Unavailable("use a reviewed head and an image for the exact base commit")
        if not 0 < self.seconds <= PAIRED_SECONDS or os.name != "posix":
            raise Unavailable("use a local Unix worker with a bounded test budget")
        with ExitStack() as stack:
            deadline = time.monotonic() + self.seconds
            # The client needs no writable home. Never leave a config directory behind on caller death.
            home = "/var/empty/code-intel-" + secrets.token_hex(16)
            env = {"HOME": home, "DOCKER_CONFIG": home, "PATH": os.defpath + ":/usr/local/bin:/opt/homebrew/bin"}
            try:
                _sweep(env, deadline)
                volumes = _docker(env, deadline, "image", "inspect", "--format", "{{json .Config.Volumes}}", self.image)
                if volumes not in ("null", "{}"):
                    raise Unavailable("the worker image must not declare writable volumes")
                sources = {sha: stack.enter_context(_Source(repo, sha, deadline, working_files)) for sha in (base, head)}
                omissions = {side: src.omitted for side, src in (("base", sources[base]), ("head", sources[head])) if src.omitted}
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise Unavailable("check the local Docker worker, pinned image and both complete Git trees") from exc
            yield _Worker(self.image, sources, deadline, env, omissions)


def _docker(env: dict[str, str], deadline: float, *args: str) -> str:
    return (
        subprocess.run([*_CLIENT, *args], env=env, timeout=_remaining(deadline), capture_output=True, check=True, stdin=subprocess.DEVNULL)
        .stdout.decode()
        .strip()
    )


def _create_args(image: str, name: str, seconds: str, command: tuple[str, ...]) -> tuple[str, ...]:
    if _LIMITS != _REQUIRED or not _NAME.fullmatch(name):
        raise Unavailable("incomplete test isolation settings")
    return (
        "create",
        "-i",
        f"--name={name}",
        f"--label={_EXPIRES}={math.ceil(time.time() + _MAX_SECONDS)}",
        *_LIMITS,
        "--entrypoint=/usr/bin/env",
        image,
        "-i",
        "PATH=/opt/bin:/usr/local/go/bin:/usr/local/cargo/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME=/tmp/home",
        "TMPDIR=/tmp",
        "GOTOOLCHAIN=local",
        "GOPROXY=off",
        "GOSUMDB=off",
        "GOTELEMETRY=off",
        "RUSTUP_HOME=/usr/local/rustup",
        "CARGO_NET_OFFLINE=true",
        "PYTHONDONTWRITEBYTECODE=1",
        "PYTHONPATH=/tmp/review",
        "NO_COLOR=1",
        "/usr/bin/timeout",
        "-s",
        "KILL",
        seconds,
        "/bin/sh",
        "-ceu",
        _ENTRY,
        "probe",
        *command,
    )


def _sweep(env: dict[str, str], deadline: float) -> None:
    """Recover a trial abandoned between create and timer startup. Never touch a concurrent trial."""
    # Docker Desktop's VM can have a different clock. Only compare timestamps from the host.
    fields = '{{.ID}} {{.Names}} {{.Label "' + _EXPIRES + '"}}'
    listing = _docker(env, deadline, "ps", "-a", "--no-trunc", "--filter", f"label={_OWNER}", "--format", fields)
    now = time.time()
    for row in listing.splitlines():
        cid, name, *expiry = row.split()
        if not _NAME.fullmatch(name):
            continue
        if not _ID.fullmatch(cid) or len(expiry) != 1 or not expiry[0].isdecimal():
            raise Unavailable("could not identify a previous worker and its deadline")
        if int(expiry[0]) < now:
            _remaining(deadline)
            _clean(env, name, cid)


def _clean(env: dict[str, str], name: str, cid: str) -> None:
    """Check auto-removal by name. On a timeout the client can leave the worker behind."""
    deadline = time.monotonic() + _CLEAN_SECONDS
    query = ("ps", "-aq", "--no-trunc", "--filter", f"name=^/{name}$", "--filter", f"label={_OWNER}")
    try:
        remaining = _docker(env, deadline, *query)
        if not remaining:
            return
        if _ID.fullmatch(remaining) and (not cid or remaining == cid):
            try:
                _docker(env, deadline, "rm", "-f", remaining)
            except subprocess.CalledProcessError:
                pass  # automatic removal may have won the race
            while _docker(env, deadline, *query):
                time.sleep(0.05)
            return
    except (Unavailable, OSError, subprocess.SubprocessError):
        pass
    raise Unavailable(f"could not confirm removal of test container {name}")


# A separate host session owns the deadline even if the caller goes away. Only the parent
# holds the write end. EOF before acknowledgement or expiry removes the one full ID.
_WATCH = """
import os, select, subprocess, sys, time
deadline = float(sys.argv[1])
os.write(1, b"1")
if select.select([0], [], [], max(0, deadline - time.monotonic()))[0] and os.read(0, 4) == b"done":
    sys.exit(0)
limit, cid, client = float(sys.argv[2]), sys.argv[3], sys.argv[4:]
stop = time.monotonic() + 2 * limit
def run(*args):
    remaining = min(limit, stop - time.monotonic())
    if remaining <= 0:
        sys.exit(1)
    return subprocess.run([*client, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=remaining)
while time.monotonic() < stop:
    try:
        if run("rm", "-f", cid).returncode == 0:
            break
        # Auto-removal may have finished while Docker was handling the request.
        found = run("ps", "-aq", "--no-trunc", "--filter", "id=" + cid)
        if found.returncode == 0 and not found.stdout.strip():
            break
    except (OSError, subprocess.TimeoutExpired):
        pass
    time.sleep(0.1)
sys.exit(1)
"""


def _timer(env: dict[str, str], cid: str, deadline: float) -> subprocess.Popen[bytes]:
    if not _ID.fullmatch(cid):
        raise Unavailable("cannot monitor an unidentified worker")
    return subprocess.Popen(
        [sys.executable, "-I", "-B", "-S", "-c", _WATCH, str(deadline), str(_CLEAN_SECONDS), cid, *_CLIENT],
        cwd="/",
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _armed(timer: subprocess.Popen[bytes], deadline: float) -> None:
    assert timer.stdout
    with selectors.DefaultSelector() as selector:
        selector.register(timer.stdout, selectors.EVENT_READ)
        if not selector.select(_remaining(deadline)) or os.read(timer.stdout.fileno(), 1) != b"1":
            raise Unavailable("the external worker deadline could not start")


@dataclass
class _Worker:
    image: str
    sources: dict[str, _Source]
    deadline: float
    env: dict[str, str]
    omissions: dict[str, dict[str, str]]

    def text(self, sha: str, path: str) -> str:
        return self.sources[sha].text(path)

    def snippet(self, sha: str, path: str, line: int) -> str:
        lines = as_lines(self.text(sha, path))
        return "\n".join(lines[max(0, line - 13) : line + 12])[:2000]

    def run(self, sha: str, path: str, source: str, command: tuple[str, ...]) -> tuple[int, str]:
        packet = self.sources[sha].packet(path, source)
        deadline = min(self.deadline, time.monotonic() + _MAX_SECONDS)
        seconds = str(math.ceil(_remaining(deadline)))
        name = "code-intel-test-" + secrets.token_hex(16)
        args = _create_args(self.image, name, seconds, command)
        cid = ""
        timer = None
        try:
            cid = _docker(self.env, deadline, *args)
            timer = _timer(self.env, cid, deadline)
            _armed(timer, deadline)
            result = _start([*_CLIENT, "start", "-ai", cid], self.env, packet, deadline)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unavailable("the isolated test could not start or timed out") from exc
        finally:
            acknowledgement = b""
            try:
                _clean(self.env, name, cid)
                acknowledgement = b"done"
            finally:
                if timer:
                    try:
                        # An empty write closes stdin. The timer still removes this ID if cleanup failed.
                        timer.communicate(acknowledgement, timeout=2 * _CLEAN_SECONDS + 1)
                    except subprocess.TimeoutExpired:
                        timer.kill()
                        timer.communicate()
        if timer is None or timer.returncode != 0:
            raise Unavailable("the external test timer expired or failed")
        return result
