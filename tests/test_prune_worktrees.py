"""Tests for tools/prune_dead_locked_worktrees.ps1 against real temp git repos.

Needs PowerShell: Windows PowerShell 5.1 (`powershell`) or PowerShell 7 (`pwsh`).
Skipped when neither is on PATH.

Run with pytest:        python -m pytest -q
or without pytest:      python tests/test_prune_worktrees.py
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "tools", "prune_dead_locked_worktrees.ps1")


def _powershell():
    names = ("powershell", "pwsh") if os.name == "nt" else ("pwsh",)
    for name in names:
        p = shutil.which(name)
        if p:
            return p
    return None


def _skip(reason):
    try:
        import pytest
    except ImportError:
        raise _Skipped(reason)
    pytest.skip(reason)


class _Skipped(Exception):
    pass


def _rmtree(path):
    def _clear_and_retry(func, p, _exc):
        # A file can vanish mid-walk (git's background maintenance drops its
        # maintenance.lock), so a missing file is already removed, not an error.
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except FileNotFoundError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_clear_and_retry)
    else:
        shutil.rmtree(path, onerror=_clear_and_retry)


def _dead_pid():
    """The pid of a process that has already exited."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class Repo:
    def __init__(self):
        # realpath: git records the resolved path (/private/var on macOS, the long
        # name for a Windows 8.3 temp path such as RUNNER~1), so compare against it.
        self.top = os.path.realpath(tempfile.mkdtemp(prefix="prune-wt-"))
        self.dir = os.path.join(self.top, "repo")
        os.makedirs(self.dir)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        with open(os.path.join(self.dir, "README.md"), "w") as fh:
            fh.write("base\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")

    def git(self, *args, cwd=None, check=True):
        r = subprocess.run(["git", "-C", cwd or self.dir] + list(args), capture_output=True, text=True)
        if check and r.returncode != 0:
            raise AssertionError("git %s failed: %s %s" % (" ".join(args), r.stdout, r.stderr))
        return r

    def agent_worktree(self, name, reason, unmerged=False, delete_folder=True):
        """Make a worktree on branch worktree-agent-<name>, lock it, optionally give the
        branch a commit main doesn't have, then optionally delete its folder."""
        path = os.path.join(self.top, "wt-" + name)
        self.git("worktree", "add", "-q", "-b", "worktree-agent-" + name, path)
        if unmerged:
            with open(os.path.join(path, name + ".txt"), "w") as fh:
                fh.write("work\n")
            self.git("add", "-A", cwd=path)
            self.git("commit", "-q", "-m", "agent work", cwd=path)
        if reason is None:
            self.git("worktree", "lock", path)
        else:
            self.git("worktree", "lock", "--reason", reason, path)
        if delete_folder:
            _rmtree(path)
        return path

    def records(self):
        out = self.git("worktree", "list", "--porcelain").stdout
        return [ln[9:].strip() for ln in out.splitlines() if ln.startswith("worktree ")]

    def branches(self):
        return self.git("branch", "--format=%(refname:short)").stdout.split()

    def run_script(self, *args):
        ps = _powershell()
        if not ps:
            _skip("PowerShell is not installed")
        cmd = [ps, "-NoProfile", "-NonInteractive"]
        if os.name == "nt":
            cmd += ["-ExecutionPolicy", "Bypass"]
        cmd += ["-File", SCRIPT, "-Repo", self.dir] + list(args)
        return subprocess.run(cmd, capture_output=True, text=True)

    def cleanup(self):
        _rmtree(self.top)


def _has(records, path):
    want = os.path.normcase(os.path.abspath(path))
    return any(os.path.normcase(os.path.abspath(r)) == want for r in records)


def test_dead_locked_record_and_merged_branch_are_removed():
    repo = Repo()
    try:
        path = repo.agent_worktree("a1", "claude agent agent-a1 (pid %d)" % _dead_pid())
        repo.git("worktree", "prune")
        assert _has(repo.records(), path), "premise: plain prune keeps a locked record"
        r = repo.run_script()
        assert r.returncode == 0, r.stdout + r.stderr
        assert not _has(repo.records(), path), r.stdout
        assert "worktree-agent-a1" not in repo.branches()
    finally:
        repo.cleanup()


def test_unmerged_branch_survives_and_is_reported():
    repo = Repo()
    try:
        path = repo.agent_worktree("b2", "claude agent agent-b2 (pid %d)" % _dead_pid(), unmerged=True)
        r = repo.run_script()
        assert r.returncode == 0, r.stdout + r.stderr
        assert not _has(repo.records(), path)
        assert "worktree-agent-b2" in repo.branches()
        assert "NOT deleted" in r.stdout
    finally:
        repo.cleanup()


def test_live_pid_missing_folder_no_pid_are_left_alone():
    repo = Repo()
    try:
        live = repo.agent_worktree("c3", "claude agent agent-c3 (pid %d)" % os.getpid())
        present = repo.agent_worktree("d4", "claude agent agent-d4 (pid %d)" % _dead_pid(),
                                      delete_folder=False)
        no_pid = repo.agent_worktree("e5", "locked by hand")
        bare = repo.agent_worktree("f6", None)
        r = repo.run_script()
        assert r.returncode == 0, r.stdout + r.stderr
        recs = repo.records()
        for p in (live, present, no_pid, bare):
            assert _has(recs, p), (p, r.stdout)
        for b in ("worktree-agent-c3", "worktree-agent-d4", "worktree-agent-e5", "worktree-agent-f6"):
            assert b in repo.branches()
    finally:
        repo.cleanup()


def test_dry_run_changes_nothing():
    repo = Repo()
    try:
        path = repo.agent_worktree("g7", "claude agent agent-g7 (pid %d)" % _dead_pid())
        r = repo.run_script("-DryRun")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "would unlock" in r.stdout
        assert _has(repo.records(), path)
        assert "worktree-agent-g7" in repo.branches()
    finally:
        repo.cleanup()


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS  " + name)
        except _Skipped as exc:
            print("SKIP  %s: %s" % (name, exc))
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    print("\n%d run, %d failed" % (len(tests), failed))
    sys.exit(1 if failed else 0)
