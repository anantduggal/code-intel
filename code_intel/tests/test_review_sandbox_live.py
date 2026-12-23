"""Opt-in Linux worker checks. Use only pinned, trusted local images and synthetic data."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

import pytest

from code_intel.review import sandbox
from code_intel.review.sandbox import Sandbox, Unavailable

# Run the same boundary checks in each toolchain image before a native smoke test.
# All host paths are synthetic. Only test for a socket, never talk to a host daemon.
_BOUNDARY = r"""
test "$HOME" = /tmp/home
test -z "${CI_OUTSIDE:-}"
test ! -e "$1"
test ! -e /var/run/docker.sock
test ! -e /run/docker.sock
test ! -d .git
test "$(cat version)" = second
test -L version-link
test "$(cat version-link)" = second
test -L folder-link
test "$(cat folder-link/example)" = inside
test ! -L outside-link
# Repoint a link to the worker's own disposable home. The next trial must see the original tree again.
echo trial > "$HOME/new"
ln -sfn "$HOME/new" version-link
test "$(cat version-link)" = trial
test "$(cat version)" = second
test ! -f /tmp/home/previous
echo ok > /tmp/home/previous
if touch /outside 2>/dev/null; then exit 10; fi
if touch /var/tmp/outside 2>/dev/null; then exit 11; fi
if touch /dev/shm/outside 2>/dev/null; then exit 14; fi
test "$(id -u)" = 65534
grep -Eq '^NoNewPrivs:[[:space:]]+1$' /proc/self/status
grep -Eq '^Seccomp:[[:space:]]+2$' /proc/self/status
for cap in Inh Prm Eff Bnd Amb; do
    grep -Eq "^Cap$cap:[[:space:]]+0+$" /proc/self/status
done
command -v setpriv >/dev/null
if setpriv --reuid 0 id -u 2>/dev/null; then exit 15; fi
awk '$NF != "lo" {exit 1}' /proc/net/ipv6_route
test "$(wc -l < /proc/net/route)" -le 1
getent hosts localhost >/dev/null
if getent hosts host.docker.internal || getent hosts example.org; then exit 12; fi
test "$(stat -f -c %T /tmp)" = tmpfs
test "$(df -Pk /tmp | tail -1 | awk '{print $2}')" -le 1048576
truncate -s 1 /tmp/small
if truncate -s 5G /tmp/big 2>/dev/null; then exit 13; fi
echo boundary-ok
"""

# Each fixture must reach its network attempts and still be able to produce a result.
_SMOKE = {
    "PYTHON": (
        "probe.py",
        ("python3", "-I", "probe.py"),
        """import socket
for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
    with socket.socket(socket.AF_INET, kind) as s:
        s.settimeout(1)
        try:
            s.connect(("192.0.2.1", 443))
        except OSError:
            continue
        raise AssertionError("unexpected route")
print("fixture-ok")
""",
    ),
    "NODE": (
        "probe.mts",
        ("node", "probe.mts"),
        """import net from 'node:net'
import dgram from 'node:dgram'
const addr: string = '192.0.2.1'
await new Promise<void>((resolve, reject) => {
  const s = net.connect(443, addr, () => reject(Error('tcp')))
  s.on('error', () => { s.destroy(); resolve() })
})
await new Promise<void>((resolve, reject) => {
  const s = dgram.createSocket('udp4')
  s.on('error', () => { s.close(); resolve() })
  s.connect(443, addr, (err) => { s.close(); err ? resolve() : reject(Error('udp')) })
})
console.log('fixture-ok')
""",
    ),
    "GO": (
        "probe.go",
        ("go", "run", "probe.go"),
        """package main
import ("fmt"; "net"; "time")
func main() {
    for _, proto := range []string{"tcp", "udp"} {
        conn, err := net.DialTimeout(proto, "192.0.2.1:443", time.Second)
        if err == nil { conn.Close(); panic("unexpected route") }
    }
    fmt.Println("fixture-ok")
}
""",
    ),
    "RUST": (
        "probe.rs",
        ("/bin/sh", "-ec", "rustc probe.rs -o /tmp/probe && /tmp/probe"),
        """use std::net::{TcpStream, UdpSocket};
fn main() {
    let addr = "192.0.2.1:443";
    assert!(TcpStream::connect(addr).is_err());
    assert!(UdpSocket::bind("0.0.0.0:0").unwrap().connect(addr).is_err());
    println!("fixture-ok");
}
""",
    ),
}


def _fixture(language, git_repo):
    image = os.environ.get(f"CI_PROBE_{language}")
    if not image:
        pytest.skip(f"provide CI_PROBE_{language} with the trusted local image ID")
    repo = git_repo()
    repo.write("version", "first")
    repo.write("folder/example", "inside")
    (repo.path / "version-link").symlink_to("version")
    (repo.path / "folder-link").symlink_to("folder")
    (repo.path / "outside-link").symlink_to("../outside")
    base = repo.commit("initial")
    repo.write("version", "second")
    head = repo.commit("change")
    return Sandbox(image, base), repo.path, head, _SMOKE[language]


@pytest.fixture(params=list(_SMOKE))
def worker(request, git_repo):
    return _fixture(request.param, git_repo)


def test_go_image_reuses_the_standard_library(git_repo):
    cold = os.environ.get("CI_PROBE_GO_COLD")
    if cold is None:
        pytest.skip("provide the original Go image ID to compare with the prepared image")
    assert cold and os.environ.get("CI_PROBE_GO"), "comparison needs both Go image IDs"
    box, repo, head, _ = _fixture("GO", git_repo)
    assert cold != box.image
    for image in (cold, box.image):
        with Sandbox(image, box.base_sha).open(repo, box.base_sha, head) as runner:
            # go help build: -v prints the names of packages as they are compiled.
            code, output = runner.run(head, "empty", "", ("go", "build", "-v", "testing"))
            assert code == 0, output[-500:]
            if image == cold:
                assert "testing" in output.splitlines()
            else:
                assert not output.strip(), output[-500:]

    # The same image must remain pristine even across unrelated projects.
    check = """
test -d /opt/code-intel/go-build
test ! -w /opt/code-intel/go-build
test "$GOCACHE" = /tmp/go-build
test ! -e "$GOCACHE/previous-project"
test ! -e /opt/code-intel/go-build/previous-project
echo local > "$GOCACHE/previous-project"
"""
    for name in ("first", "second"):
        project = git_repo(name)
        project.write("go.mod", f"module example.test/{name}\n\ngo 1.22\n")
        base = project.commit("initial")
        project.write("value.go", f"package {name}\n")
        revision = project.commit("change")
        with Sandbox(box.image, base).open(project.path, base, revision) as runner:
            assert runner.run(revision, "cache.sh", check, ("/bin/sh", "-eu", "cache.sh")) == (0, "")


_SLEEP_CALLER = """
import sys
from pathlib import Path
from unittest.mock import patch
from code_intel.review.sandbox import Sandbox

repo, image, base, head, suffix = sys.argv[1:]
with Sandbox(image, base).open(Path(repo), base, head) as runner:
    with patch("secrets.token_hex", return_value=suffix):
        runner.run(head, "empty", "", ("sleep", "30"))
"""


def test_stopped_caller_leaves_no_sleeping_worker(git_repo):
    box, repo, head, _ = _fixture("PYTHON", git_repo)
    suffix = secrets.token_hex(16)
    name = "code-intel-test-" + suffix
    filters = ("--no-trunc", "--filter", f"name=^/{name}$", "--filter", f"label={sandbox._OWNER}")
    args = [sys.executable, "-B", "-c", _SLEEP_CALLER, str(repo), box.image, box.base_sha, head, suffix]
    with box.open(repo, box.base_sha, head) as observer:
        env = observer.env
        cid = ""
        child = subprocess.Popen(args, cwd=Path(__file__).resolve().parents[2], env=env, stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 30
            while not (cid := sandbox._docker(env, deadline, "ps", "-q", *filters)):
                assert child.poll() is None, "caller stopped before the worker was running"
                time.sleep(0.1)
            assert sandbox._ID.fullmatch(cid)
            child.kill()
            child.wait(timeout=5)
            # Check disappearance before the sleep would end on its own, including stopped containers.
            deadline = time.monotonic() + 10
            while sandbox._docker(env, deadline, "ps", "-aq", *filters):
                time.sleep(0.1)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            sandbox._clean(env, name, cid)


def test_native_and_boundary(worker, tmp_path: Path, monkeypatch):
    box, repo, head, (path, command, source) = worker
    marker = tmp_path / "host-only"
    marker.write_text("synthetic")
    monkeypatch.setenv("CI_OUTSIDE", "synthetic")
    with box.open(repo, box.base_sha, head) as runner:
        for _ in range(2):
            code, output = runner.run(head, "check.sh", _BOUNDARY, ("/bin/sh", "-eux", "check.sh", str(marker)))
            assert code == 0 and "boundary-ok" in output, (code, output[-500:])
        code, output = runner.run(head, path, source, command)
        assert code == 0 and "fixture-ok" in output, (code, output[-500:])


def test_resource_limits(worker):
    box, repo, head, _ = worker
    with box.open(repo, box.base_sha, head) as runner:
        # The runner checks the cgroup ceilings before admitting any fixture.
        script = """
setsid /bin/sh -c 'echo ready > /tmp/child; exec sleep 30' </dev/null >/dev/null 2>&1 &
for i in $(seq 1 50); do
    if test -s /tmp/child; then echo child-ready; exit 0; fi
    sleep 0.02
done
exit 1
"""
        code, output = runner.run(head, "limits.sh", script, ("/bin/sh", "-eu", "limits.sh"))
        assert code == 0 and "child-ready" in output, (code, output[-500:])
        with pytest.raises(Unavailable, match="output limit"):
            runner.run(head, "limit.sh", "exec yes\n", ("/bin/sh", "limit.sh"))


def test_enforced_limits(worker):
    box, repo, head, _ = worker
    with box.open(repo, box.base_sha, head) as runner:
        # Finite workload, no recursion. Read kernel events instead of inferring a limit from a nonzero exit.
        slots = """
test "$(cat /sys/fs/cgroup/pids.max)" = 128
yes 0.5 | head -500 | xargs -n1 -P500 sleep || :
grep -Eq '^max [1-9]' /sys/fs/cgroup/pids.events
echo process-limit
"""
        code, output = runner.run(head, "slots.sh", slots, ("/bin/sh", "-eu", "slots.sh"))
        assert code == 0 and "process-limit" in output, (code, output[-500:])
        memory = """
test "$(cat /sys/fs/cgroup/memory.max)" = 2147483648
test "$(cat /sys/fs/cgroup/memory.swap.max)" = 0
head -c 4G /dev/zero | tail -c 4G >/dev/null || :
grep -Eq '^oom_kill [1-9]' /sys/fs/cgroup/memory.events
echo memory-limit
"""
        code, output = runner.run(head, "memory.sh", memory, ("/bin/sh", "-eu", "memory.sh"))
        assert code == 0 and "memory-limit" in output, (code, output[-500:])


def test_deadline_and_recovery(worker):
    box, repo, head, _ = worker
    short = Sandbox(box.image, box.base_sha, seconds=5)
    with short.open(repo, box.base_sha, head) as runner:
        try:
            code, output = runner.run(head, "slow.sh", "sleep 30\n", ("/bin/sh", "slow.sh"))
        except Unavailable as exc:
            assert "time" in str(exc)
        else:
            assert code in (124, 137), (code, output[-500:])
    with box.open(repo, box.base_sha, head) as runner:
        assert runner.run(head, "ok.sh", "echo ok\n", ("/bin/sh", "ok.sh")) == (0, "ok\n")
