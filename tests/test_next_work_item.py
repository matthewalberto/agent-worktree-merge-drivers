"""Tests for tools/next_work_item.py against real temp git repos with worktrees.

Run with pytest:        python -m pytest -q
or without pytest:      python tests/test_next_work_item.py
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "tools", "next_work_item.py")

QUEUE = """key,parent,links,status,title
DOC-1,,,done,Pick a docs theme
DOC-2,,,todo,Write the install guide
DOC-3,DOC-2,,todo,Screenshots for the install guide
DOC-4,,DOC-5,todo,Rename the config page
DOC-5,,DOC-6,todo,Fix links to the config page
DOC-6,,,todo,Redirect the old config URL
DOC-7,,,todo,Write the upgrade notes
DOC-8,,,todo,Write the FAQ
"""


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


class Repo:
    def __init__(self, queue=QUEUE, queue_name="work-queue.csv"):
        # realpath: git records the resolved path (/private/var on macOS, the long
        # name for a Windows 8.3 temp path such as RUNNER~1), so work from it.
        self.top = os.path.realpath(tempfile.mkdtemp(prefix="next-item-"))
        self.dir = os.path.join(self.top, "repo")
        os.makedirs(self.dir)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        self.write(self.dir, queue_name, queue)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "queue")

    def git(self, *args, cwd=None, check=True):
        r = subprocess.run(["git", "-C", cwd or self.dir] + list(args), capture_output=True, text=True)
        if check and r.returncode != 0:
            raise AssertionError("git %s failed: %s %s" % (" ".join(args), r.stdout, r.stderr))
        return r

    @staticmethod
    def write(where, rel, text):
        full = os.path.join(where, *rel.split("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", newline="\n") as fh:
            fh.write(text)

    def worktree(self, name, start="main"):
        path = os.path.join(self.top, "wt-" + name)
        self.git("worktree", "add", "-q", "-b", name, path, start)
        return path

    def commit(self, path, files=None, message="work"):
        for rel, text in (files or {}).items():
            self.write(path, rel, text)
        self.git("add", "-A", cwd=path)
        self.git("commit", "-q", "--allow-empty", "-m", message, cwd=path)

    def run(self, *args, cwd=None):
        return subprocess.run([sys.executable, SCRIPT, "--json"] + list(args),
                              cwd=cwd or self.dir, capture_output=True, text=True)

    def result(self, *args, cwd=None):
        r = self.run(*args, cwd=cwd)
        assert r.returncode in (0, 1), r.stdout + r.stderr
        out = json.loads(r.stdout)
        out["avail_keys"] = [x["key"] for x in out["available"]]
        out["why"] = {s["key"]: s["reason"] for s in out["skipped"]}
        return out

    def cleanup(self):
        _rmtree(self.top)


def test_claims_families_and_merged_branch():
    repo = Repo()
    try:
        # Unmerged, claims DOC-3 by work path: its parent DOC-2 is blocked too.
        a = repo.worktree("agent-a")
        repo.commit(a, {"work/DOC-3/draft.md": "draft\n"})
        # Merged into main: its DOC-7 work no longer blocks.
        b = repo.worktree("agent-b")
        repo.commit(b, {"work/DOC-7.md": "notes\n"})
        repo.git("merge", "-q", "--no-ff", "-m", "merge agent-b", "agent-b")
        # Unmerged, explicit trailer on DOC-6: DOC-5 and DOC-4 are linked to it by a chain.
        c = repo.worktree("agent-c")
        repo.commit(c, {"notes.txt": "x\n"}, message="Start redirects\n\nClaims: DOC-6")

        out = repo.result()
        assert out["next"]["key"] == "DOC-7", out
        assert out["avail_keys"] == ["DOC-7", "DOC-8"], out
        assert "agent-a" in out["why"]["DOC-3"] and "work/DOC-3/draft.md" in out["why"]["DOC-3"]
        assert out["why"]["DOC-2"].startswith("family of DOC-3"), out["why"]
        assert "agent-c" in out["why"]["DOC-6"] and "trailer" in out["why"]["DOC-6"]
        for k in ("DOC-4", "DOC-5"):
            assert out["why"][k].startswith("family of DOC-6"), out["why"]
        assert out["why"]["DOC-1"] == "status done"
        assert not any("agent-b" in v for v in out["why"].values()), out["why"]
    finally:
        repo.cleanup()


def test_link_chain_prevents_split_from_the_far_end():
    repo = Repo()
    try:
        # A claim on DOC-4 must block DOC-6, two links away, so no session takes it.
        a = repo.worktree("agent-a")
        repo.commit(a, {"work/DOC-4/plan.md": "plan\n"})
        out = repo.result("--list")
        assert "DOC-6" not in out["avail_keys"] and "DOC-5" not in out["avail_keys"], out
        assert out["why"]["DOC-6"].startswith("family of DOC-4"), out["why"]
        assert out["avail_keys"] == ["DOC-2", "DOC-3", "DOC-7", "DOC-8"], out
    finally:
        repo.cleanup()


def test_sibling_that_merged_this_branch_does_not_block_it():
    repo = Repo()
    try:
        me = repo.worktree("agent-me")
        repo.commit(me, {"work/DOC-8/faq.md": "faq\n"})
        other = repo.worktree("agent-other")
        repo.git("merge", "-q", "--no-ff", "-m", "take agent-me", "agent-me", cwd=other)
        # From agent-me's own worktree, its own item is not "in flight elsewhere".
        out = repo.result(cwd=me)
        assert "DOC-8" not in out["why"], out["why"]
        assert "DOC-8" in out["avail_keys"]
        # From main, agent-me and agent-other both hold DOC-8.
        out = repo.result()
        assert "DOC-8" in out["why"]
    finally:
        repo.cleanup()


def test_claims_file_status_and_non_worktree_branch():
    repo = Repo()
    try:
        repo.write(repo.dir, "claims.csv", "key,by\nDOC-7,a person on a laptop\n")
        # A branch with no worktree is ignored unless --all-branches.
        loose = repo.worktree("loose")
        repo.commit(loose, {"work/DOC-8.md": "x\n"})
        repo.git("worktree", "remove", "--force", loose)

        out = repo.result("--claims-file", "claims.csv")
        assert "a person on a laptop" in out["why"]["DOC-7"], out["why"]
        assert "DOC-8" in out["avail_keys"], out
        out = repo.result("--claims-file", "claims.csv", "--all-branches")
        assert "loose" in out["why"]["DOC-8"], out["why"]
    finally:
        repo.cleanup()


def test_json_queue_custom_columns_and_nothing_available():
    items = [
        {"id": "M-1", "group": "", "related": ["M-2"], "state": "open", "title": "Move users table"},
        {"id": "M-2", "group": "", "related": [], "state": "in-progress", "title": "Move orders table"},
        {"id": "M-3", "group": "M-1", "related": [], "state": "open", "title": "Backfill users"},
    ]
    repo = Repo(queue=json.dumps({"items": items}), queue_name="migrations.json")
    try:
        args = ["--queue", "migrations.json", "--key-col", "id", "--parent-col", "group",
                "--links-col", "related", "--status-col", "state", "--open-status", "open"]
        r = repo.run(*args)
        assert r.returncode == 1, r.stdout + r.stderr
        out = json.loads(r.stdout)
        assert out["next"] is None and out["available"] == []
        why = {s["key"]: s["reason"] for s in out["skipped"]}
        assert why["M-2"] == "status in-progress in the queue"
        assert why["M-3"].startswith("family of M-2"), why
    finally:
        repo.cleanup()


def test_text_output_and_read_only():
    repo = Repo()
    try:
        a = repo.worktree("agent-a")
        repo.commit(a, {"work/DOC-2.md": "x\n"})
        before = repo.git("status", "--porcelain").stdout
        refs = repo.git("for-each-ref").stdout
        r = subprocess.run([sys.executable, SCRIPT], cwd=repo.dir, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        assert r.stdout.startswith("next: DOC-4"), r.stdout
        assert "skipped DOC-3: family of DOC-2, claimed by branch agent-a" in r.stdout, r.stdout
        assert repo.git("status", "--porcelain").stdout == before
        assert repo.git("for-each-ref").stdout == refs
    finally:
        repo.cleanup()


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS  " + name)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print("FAIL  %s: %s" % (name, exc))
    print("\n%d run, %d failed" % (len(tests), failed))
    sys.exit(1 if failed else 0)
