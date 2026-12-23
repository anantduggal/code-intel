"""Exercise only our own data. A fake runtime never executes the test payload."""

from __future__ import annotations

import io
import subprocess
import sys
import tarfile
import tempfile
import time

import pytest

from code_intel.review import sandbox
from code_intel.review.sandbox import Sandbox, Unavailable

IMAGE = "sha256:" + "a" * 64
CID = "b" * 64


def _member_bytes(tar: tarfile.TarFile, path: str) -> bytes:
    member = tar.extractfile(path)
    assert member is not None
    with member:
        return member.read()


def _repo(git_repo):
    repo = git_repo()
    repo.write(".gitattributes", "*.ts export-ignore\n")
    repo.write("lib/a.ts", "v1")
    base = repo.commit("initial")
    repo.write("lib/a.ts", "v2")
    head = repo.commit("later")
    repo.write("lib/a.ts", "dirty")
    repo.write("ignored", "outside")
    return repo, base, head


@pytest.mark.parametrize("image", ["", "latest", "a" * 64, "--privileged"])
def test_no_implicit_execution(image, tmp_path):
    with pytest.raises(Unavailable, match="image"):
        with Sandbox(image, "b" * 40).open(tmp_path, "b" * 40, "c" * 40):
            pytest.fail("not a pinned image")


def test_requires_two_pinned_commits_and_the_matching_environment(tmp_path):
    for base, head in [("b" * 40, "WORKTREE"), ("HEAD", "c" * 40), ("d" * 40, "c" * 40)]:
        with pytest.raises(Unavailable, match="commit"):
            with Sandbox(IMAGE, "b" * 40).open(tmp_path, base, head):
                pytest.fail("unbound revision")


@pytest.mark.parametrize("name", ["/abs", "../bad", "./x", "a/../b", ".git/config", "a\\x", "a\nb", "lib/a.ts"])
def test_rejects_path_escapes_and_tracked_file_replacement(git_repo, name):
    repo, base, _ = _repo(git_repo)
    with sandbox._Source(repo.path, base, time.monotonic() + 10) as src, pytest.raises(Unavailable):
        src.packet(name, "probe")


def test_packs_internal_files_and_folders_after_test_without_following_links(git_repo, monkeypatch):
    repo, base, _ = _repo(git_repo)
    (repo.path / "lib" / "alias").symlink_to("../lib/a.ts")
    (repo.path / "folder").symlink_to("lib")
    head = repo.commit("links")
    # The uncommitted checkout and the Git tree now disagree about the target.
    repo.write("lib/a.ts", "uncommitted")
    monkeypatch.setattr(sandbox, "_docker", lambda *a: "null" if "image" in a else "")
    with Sandbox(IMAGE, base).open(repo.path, base, head) as worker:
        assert not worker.omissions
        assert not worker.text(head, "folder/a.ts") and not worker.text(head, "lib/alias")
        source = worker.sources[head]
        for probe in ("one", "two"):
            with tarfile.open(fileobj=source.packet(probe, "probe")) as tar:
                members = tar.getmembers()
                assert [m.name for m in members if m.isfile()] == [".gitattributes", "ignored", "lib/a.ts", probe]
                assert all(m.issym() for m in members[-2:])
                assert {m.name: m.linkname for m in members[-2:]} == {"folder": "lib", "lib/alias": "../lib/a.ts"}
                assert _member_bytes(tar, "lib/a.ts") == b"dirty"
        for name in ("folder", "folder/probe", "lib/alias/probe"):
            with pytest.raises(Unavailable, match="new file"):
                source.packet(name, "probe")


def test_links_must_stay_inside_the_packed_tree_at_every_step(git_repo, tmp_path):
    repo, _, _ = _repo(git_repo)
    outside = tmp_path / "outside"
    outside.write_text("private fixture")
    links = {
        "outside": "../outside",
        "absolute": str(outside),
        "reentry": "../repo/lib/a.ts",
        "missing": "absent",
        "missing_parent": "absent/../lib/a.ts",
        "through_file": "lib/a.ts/../a.ts",
        "chain": "outside",
        "loop1": "loop2",
        "loop2": "loop1",
        "link_to_parent": ".",
    }
    for name, target in links.items():
        (repo.path / name).symlink_to(target)
    head = repo.commit("unsupported links")
    with sandbox._Source(repo.path, head, time.monotonic() + 10) as source:
        assert set(source.omitted) == set(links)
        packet = source.packet("test.ts", "probe")
        assert b"private fixture" not in packet.read()
        packet.seek(0)
        with tarfile.open(fileobj=packet) as tar:
            assert all(m.isfile() for m in tar)
            assert not set(tar.getnames()).intersection(links)


def test_never_pack_an_entry_under_a_link(git_repo, monkeypatch):
    repo, base, _ = _repo(git_repo)
    original = sandbox._git

    def listing(*args, **kwargs):
        result = original(*args, **kwargs)
        if "ls-tree" in args:
            meta = result.split(b"\t", 1)[0].replace(b"100644", b"120000")
            return result + meta + b"\tlib\0"
        return result

    monkeypatch.setattr(sandbox, "_git", listing)
    with pytest.raises(Unavailable, match="parent"), sandbox._Source(repo.path, base, time.monotonic() + 10):
        pytest.fail("accepted a link as the parent of a file")


def test_same_commit_fresh_input_no_ignored_files_or_previous_probe(git_repo):
    repo, base, _ = _repo(git_repo)
    with sandbox._Source(repo.path, base, time.monotonic() + 10) as src:
        for test in ("lib/one.test.ts", "lib/two.test.ts"):
            with tarfile.open(fileobj=src.packet(test, "probe")) as tar:
                assert set(tar.getnames()) == {".gitattributes", "lib/a.ts", test}
                assert _member_bytes(tar, "lib/a.ts") == b"v1"
                assert _member_bytes(tar, test) == b"probe"
    assert src.file.closed


def test_worktree_packs_only_the_listed_files_and_freezes_them_once(git_repo, tmp_path):
    repo, _, _ = _repo(git_repo)
    outside = tmp_path / "private"
    outside.write_text("outside fixture")
    (repo.path / "link").symlink_to(outside)
    with sandbox._Source(repo.path, sandbox.WORKTREE, time.monotonic() + 10, ["lib/a.ts", "link"]) as source:
        repo.write("lib/a.ts", "edited later")
        assert source.text("lib/a.ts") == "dirty"
        assert source.omitted == {"link": "link"}
        with tarfile.open(fileobj=source.packet("test.py", "probe")) as tar:
            assert tar.getnames() == ["lib/a.ts", "test.py"]
            assert _member_bytes(tar, "lib/a.ts") == b"dirty"
    assert source.file.closed


def test_worktree_never_reads_below_a_directory_link(git_repo):
    repo, _, _ = _repo(git_repo)
    (repo.path / "alias").symlink_to("lib")
    with pytest.raises(OSError), sandbox._Source(repo.path, sandbox.WORKTREE, time.monotonic() + 10, ["alias/a.ts"]):
        pytest.fail("a linked directory was traversed")


def test_worktree_keeps_an_internal_file_link_only_if_its_target_is_in_the_copy(git_repo):
    repo, _, _ = _repo(git_repo)
    (repo.path / "alias").symlink_to("lib/a.ts")
    with sandbox._Source(repo.path, sandbox.WORKTREE, time.monotonic() + 10, ["alias", "lib/a.ts"]) as source:
        with tarfile.open(fileobj=source.packet("test.py", "probe")) as tar:
            assert tar.getmember("alias").issym()
            assert tar.getmember("alias").linkname == "lib/a.ts"
    with sandbox._Source(repo.path, sandbox.WORKTREE, time.monotonic() + 10, ["alias"]) as source:
        assert source.omitted == {"alias": "link"}


def test_worktree_rejects_changes_during_copy(git_repo, monkeypatch):
    repo, _, _ = _repo(git_repo)
    addfile = tarfile.TarFile.addfile

    def change(tar, info, fileobj):
        addfile(tar, info, fileobj)
        repo.write("replacement", "a different file").replace(repo.path / info.name)

    monkeypatch.setattr(tarfile.TarFile, "addfile", change)
    with pytest.raises(Unavailable, match="changed"), sandbox._Source(repo.path, sandbox.WORKTREE, time.monotonic() + 10, ["lib/a.ts"]):
        pytest.fail("a stale test copy was accepted")


def test_timed_out_local_runner_releases_the_pipe_for_the_next_run():
    with pytest.raises(Unavailable, match="time"):
        sandbox._capture([sys.executable, "-I", "-c", "import time; time.sleep(10)"], {}, None, time.monotonic() + 0.25, local=True)
    code, output = sandbox._capture([sys.executable, "-I", "-c", "print('ready')"], {}, None, time.monotonic() + 10, local=True)
    assert (code, output) == (0, b"ready\n")


def _with_entries(git_repo):
    repo, _, earlier = _repo(git_repo)
    (repo.path / "link").symlink_to("../absent")
    repo.git("add", "link")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{earlier},vendor")
    repo.git("commit", "-qm", "metadata")
    base = repo.head()
    repo.write("lib/a.ts", "v3")
    repo.git("commit", "-qm", "new", "--", "lib/a.ts")
    return repo, base, repo.head()


def test_omissions_are_named_by_side_and_never_materialized(git_repo, monkeypatch):
    repo, base, head = _with_entries(git_repo)
    monkeypatch.setattr(sandbox, "_docker", lambda *a: "null" if "image" in a else "")
    with Sandbox(IMAGE, base).open(repo.path, base, head) as worker:
        assert worker.omissions == {side: {"link": "link", "vendor": "submodule"} for side in ("base", "head")}
        for src in worker.sources.values():
            with tarfile.open(fileobj=src.packet("test.ts", "probe")) as tar:
                assert set(tar.getnames()) == {".gitattributes", "lib/a.ts", "test.ts"}
                assert all(member.isfile() for member in tar)
            with pytest.raises(Unavailable, match="could not run: link link left out"):
                src.packet("link", "probe")
            with pytest.raises(Unavailable, match="submodule vendor left out"):
                src.packet("vendor/test.ts", "probe")
            with pytest.raises(Unavailable, match="new file"):
                src.packet("lib/a.ts/test.ts", "probe")


@pytest.mark.parametrize("change", ["added", "removed", "retargeted", "gitlink"])
def test_changed_omissions_are_recorded_for_each_revision(git_repo, monkeypatch, change):
    repo, base, head = _with_entries(git_repo)
    if change == "gitlink":
        repo.git("update-index", "--cacheinfo", f"160000,{head},vendor")
    elif change == "added":
        (repo.path / "another").symlink_to("link")
        repo.git("add", "another")
    elif change == "retargeted":
        repo.git("update-index", "--cacheinfo", "120000," + repo.git("rev-parse", "HEAD:lib/a.ts") + ",link")
    else:
        repo.git("update-index", "--force-remove", "link")
    repo.git("commit", "-qm", change)
    monkeypatch.setattr(sandbox, "_docker", lambda *a: "null" if "image" in a else "")
    with Sandbox(IMAGE, base).open(repo.path, base, repo.head()) as worker:
        assert worker.omissions["base"] == {"link": "link", "vendor": "submodule"}
        assert ("link" in worker.omissions["head"]) == (change != "removed")
        assert ("another" in worker.omissions["head"]) == (change == "added")
        assert worker.omissions["head"]["vendor"] == "submodule"


def test_isolated_argv_and_cleanup_on_timeout(monkeypatch, git_repo):
    repo, base, head = _repo(git_repo)
    seen = []
    monkeypatch.setenv("INHERIT_ME", "no")

    def fake(cmd, **kwargs):
        if cmd[0] == "git":
            return original(cmd, **kwargs)
        assert "INHERIT_ME" not in kwargs["env"]
        seen.append(cmd)
        if "ps" in cmd:
            if "--format" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout=b"")
            ids = b"" if any("rm" in prev for prev in seen) else CID.encode()
            return subprocess.CompletedProcess(cmd, 0, stdout=ids)
        return subprocess.CompletedProcess(cmd, 0, stdout=(CID + "\n").encode() if "create" in cmd else b"null\n")

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("start", 1)

    original = subprocess.run
    monkeypatch.setattr(sandbox, "_CLIENT", ["fake-runtime"])
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.setattr(sandbox, "_start", timeout)
    with Sandbox(IMAGE, base).open(repo.path, base, head) as worker, pytest.raises(Unavailable):
        worker.run(head, "test_probe.py", "probe", ("pytest", "test_probe.py"))
    create = next(cmd for cmd in seen if "create" in cmd)
    for flag in (
        "--read-only",
        "--network=none",
        "--pull=never",
        "--pids-limit=128",
        "--cap-drop=ALL",
        "--memory=2g",
        "--memory-swap=2g",
        "--cpus=1",
        "--security-opt=no-new-privileges",
        "--security-opt=seccomp=builtin",
        "--user=65534:65534",
        "--tmpfs=/tmp:rw,nosuid,nodev,exec,size=1g,mode=1777",
        "--tmpfs=/dev/shm:ro,nosuid,nodev,noexec,size=1m",
    ):
        assert flag in create
    assert not any(arg.startswith(("--volume", "--mount", "--privileged")) for arg in create)
    assert {"--rm", "--init", "--label=owner=code-intel-review", "--log-driver=none"} <= set(create)
    assert any(arg.startswith("--name=code-intel-test-") for arg in create)
    assert any(cmd[-3:] == ["rm", "-f", CID] for cmd in seen)
    assert "ps" in seen[-1]


@pytest.mark.parametrize("flag", ["--init", "--rm", "--pids-limit=128", "--read-only", "--network=none", "--security-opt=seccomp=builtin"])
def test_missing_limit_prevents_container_creation(flag, monkeypatch):
    monkeypatch.setattr(sandbox, "_LIMITS", tuple(limit for limit in sandbox._LIMITS if limit != flag))
    with pytest.raises(Unavailable, match="isolation"):
        sandbox._create_args(IMAGE, "code-intel-test-" + "a" * 32, "20", ("true",))


def test_deadline_fails_before_exec():
    with pytest.raises(Unavailable, match="time"):
        sandbox._start(["unreachable"], {}, io.BytesIO(), time.monotonic() - 1)


def test_go_cache_is_private_to_each_trial(tmp_path):
    assert "/opt/code-intel/go-build" in sandbox._ENTRY
    assert sandbox._GO_CACHE in sandbox._ENTRY.split("tar -xf -")[0]
    seed = tmp_path / "image/go-build"
    seed.mkdir(parents=True)
    (seed / "std").write_text("original")
    for trial in ("first", "second"):
        (tmp_path / trial).mkdir()
        script = sandbox._GO_CACHE.replace("/opt/code-intel/", "./image/").replace("/tmp/", f"./{trial}/")
        check = """
test "$(cat "$GOCACHE/std")" = original
test ! -e "$GOCACHE/project"
echo changed > "$GOCACHE/std"
echo private > "$GOCACHE/project"
"""
        subprocess.run(["/bin/sh", "-ceu", script + check], cwd=tmp_path, env={}, timeout=5, check=True)
    assert (seed / "std").read_text() == "original"
    assert not (seed / "project").exists()


def test_go_cache_is_optional_but_a_failed_copy_stops_admission(tmp_path):
    script = sandbox._GO_CACHE.replace("/opt/code-intel/", "./image/").replace("/tmp/", "./scratch/")
    cmd = ["/bin/sh", "-ceu", script + '\necho "${GOCACHE:-cold}"']
    assert subprocess.check_output(cmd, cwd=tmp_path, env={}, timeout=5) == b"cold\n"
    (tmp_path / "image/go-build").mkdir(parents=True)
    (tmp_path / "scratch").write_text("unavailable")
    result = subprocess.run(cmd, cwd=tmp_path, env={}, timeout=5, capture_output=True)
    assert result.returncode != 0 and not result.stdout


@pytest.mark.parametrize("bad", ["", "Seccomp", "NoNewPrivs", "CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb", "missing"])
def test_entry_checks_effective_policy(tmp_path, bad):
    status = tmp_path / "status"
    fields = {"Seccomp": 2, "NoNewPrivs": 1, "CapInh": 0, "CapPrm": 0, "CapEff": 0, "CapBnd": 0, "CapAmb": 0}
    if bad == "missing":
        del fields["Seccomp"]
    elif bad:
        fields[bad] = int(not fields[bad])
    status.write_text("".join(f"{key}:\t{value}\n" for key, value in fields.items()))
    assert sandbox._SECURITY in sandbox._ENTRY
    script = sandbox._SECURITY.replace("/proc/self/status", "./status")
    result = subprocess.run(["/bin/sh", "-ceu", script], cwd=tmp_path, timeout=5)
    assert (result.returncode == 0) is (not bad)


def test_start_failure_is_unavailable_even_with_exit_one():
    with tempfile.TemporaryFile() as packet, pytest.raises(Unavailable, match="start"):
        sandbox._start(["/bin/sh", "-c", "exit 1"], {}, packet, time.monotonic() + 5)


def test_tree_listing_rejects_excess_entries_while_reading(monkeypatch):
    monkeypatch.setattr(sandbox, "_MAX_FILES", 2)
    with pytest.raises(Unavailable, match="too many"):
        sandbox._capture(["/bin/sh", "-c", r"printf 'a\000b\000c\000'"], {}, None, time.monotonic() + 5, tree=True)


def test_socket_home_is_not_the_environment(monkeypatch):
    monkeypatch.setenv("HOME", "/tmp/foreign")
    assert "/tmp/foreign" not in " ".join(sandbox._client("darwin"))


def test_sweep_only_removes_expired_review_trials(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    name = "code-intel-test-" + "a" * 32
    other = "code-intel-test-" + "b" * 32
    removed = []
    args = sandbox._create_args(IMAGE, other, "20", ("true",))
    assert f"--label=code-intel.expires={now + sandbox._MAX_SECONDS}" in args

    def ps(env, deadline, *args):
        assert "label=owner=code-intel-review" in args
        assert '.Label "code-intel.expires"' in args[-1] and ".CreatedAt" not in args[-1]
        return f"{CID} {name} {now - 1}\n{'c' * 64} {other} {now + 1}\n{'d' * 64} other {now - 1}"

    monkeypatch.setattr(sandbox, "_docker", ps)
    monkeypatch.setattr(sandbox, "_clean", lambda env, n, cid: removed.append((n, cid)))
    sandbox._sweep({}, time.monotonic() + 10)
    assert removed == [(name, CID)]


def test_cleanup_failure_prevents_new_trial(monkeypatch, tmp_path):
    def unavailable(*_):
        raise Unavailable("stale review trial")

    monkeypatch.setattr(sandbox, "_sweep", unavailable)
    monkeypatch.setattr(sandbox, "_docker", lambda *a: pytest.fail("worker must not start"))
    with pytest.raises(Unavailable, match="stale"), Sandbox(IMAGE, "a" * 40).open(tmp_path, "a" * 40, "b" * 40):
        pytest.fail("unsafe worker")


@pytest.fixture
def timer_receipt(monkeypatch, tmp_path):
    receipt = tmp_path / "receipt"
    fake = "import sys, pathlib; pathlib.Path(sys.argv[1]).write_text(' '.join(sys.argv[2:]))"
    monkeypatch.setattr(sandbox, "_CLIENT", [sys.executable, "-I", "-B", "-c", fake, str(receipt)])
    return receipt


def test_unconfirmed_cleanup_keeps_external_removal_armed(monkeypatch, git_repo, timer_receipt):
    repo, base, head = _repo(git_repo)

    def docker(env, deadline, command, *args):
        return {"ps": "", "image": "null", "create": CID}[command]

    def failed_cleanup(env, name, cid):
        assert cid == CID
        raise Unavailable("could not confirm removal")

    monkeypatch.setattr(sandbox, "_docker", docker)
    monkeypatch.setattr(sandbox, "_start", lambda *args: (0, "ok"))
    monkeypatch.setattr(sandbox, "_clean", failed_cleanup)
    with Sandbox(IMAGE, base).open(repo.path, base, head) as worker, pytest.raises(Unavailable, match="could not confirm"):
        worker.run(head, "probe.py", "", ("true",))
    assert timer_receipt.read_text() == "rm -f " + CID


def test_timer_retries_a_transient_cleanup_failure(monkeypatch, tmp_path):
    receipt = tmp_path / "attempts"
    fake = """
from pathlib import Path
import sys
p = Path(sys.argv[1])
if sys.argv[2] == "rm":
    with p.open("a") as log:
        print(" ".join(sys.argv[2:]), file=log)
    sys.exit(len(p.read_text().splitlines()) == 1)
if len(p.read_text().splitlines()) == 1:
    print(sys.argv[-1].removeprefix("id="))
"""
    monkeypatch.setattr(sandbox, "_CLIENT", [sys.executable, "-I", "-B", "-c", fake, str(receipt)])
    with sandbox._timer({}, CID, time.monotonic() + 5) as proc:
        proc.communicate(b"", timeout=15)
    assert proc.returncode != 0 and receipt.read_text().splitlines() == ["rm -f " + CID] * 2


def test_paired_budget_still_caps_each_worker(monkeypatch, git_repo, timer_receipt):
    repo, base, head = _repo(git_repo)
    seen = []

    def docker(env, deadline, command, *args):
        if command == "create":
            seen.append(deadline)
            assert args[args.index("KILL") + 1] == str(sandbox._MAX_SECONDS)
        return {"ps": "", "image": "null", "create": CID}[command]

    def start(cmd, env, packet, deadline):
        assert seen == [deadline]
        assert 0 < deadline - time.monotonic() <= sandbox._MAX_SECONDS
        return 0, "ok"

    monkeypatch.setattr(sandbox, "_docker", docker)
    monkeypatch.setattr(sandbox, "_start", start)
    assert Sandbox().seconds == sandbox._MAX_SECONDS
    with Sandbox(IMAGE, base, seconds=4 * sandbox._MAX_SECONDS).open(repo.path, base, head) as worker:
        assert worker.run(head, "empty", "", ("true",)) == (0, "ok")
        assert worker.deadline > seen[0] and not timer_receipt.exists()


@pytest.mark.parametrize("signal", [b"done", b"", None])
def test_external_timer_uses_exact_id_on_disconnect_or_expiry(timer_receipt, signal):
    deadline = time.monotonic() + (0.1 if signal is None else 4)
    with sandbox._timer({}, CID, deadline) as proc:
        if signal is not None:
            proc.communicate(signal, timeout=6)
        else:
            proc.wait(timeout=6)
    if signal:
        assert proc.returncode == 0 and not timer_receipt.exists()
    else:
        assert proc.returncode != 0 and timer_receipt.read_text() == "rm -f " + CID


@pytest.mark.parametrize(
    ("flags", "route4", "route6", "allowed"),
    [
        ("0x80", "", "lo", True),
        ("0x81", "", "lo", False),
        ("0x80", "other", "lo", False),
        ("0x80", "", "other", False),
        (None, "", "lo", False),
    ],
)
def test_network_admission(tmp_path, flags, route4, route6, allowed):
    # Linux exposes inactive devices and non-device files alongside loopback.
    net = tmp_path / "sys/class/net"
    (net / "lo").mkdir(parents=True)
    (net / "lo/flags").write_text("0x9\n")
    (net / "metadata").touch()
    (net / "other").mkdir()
    if flags is not None:
        (net / "other/flags").write_text(flags + "\n")
    routes = tmp_path / "proc/net"
    routes.mkdir(parents=True)
    (routes / "route").write_text("Iface Destination\n" + route4)
    (routes / "ipv6_route").write_text("0 " * 9 + route6 + "\n")
    script = sandbox._NETWORK.replace("/sys/", "./sys/").replace("/proc/", "./proc/")
    result = subprocess.run(["/bin/sh", "-ceu", script], cwd=tmp_path, timeout=5)
    assert (result.returncode == 0) is allowed
