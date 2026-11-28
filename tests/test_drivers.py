"""End-to-end tests: build a real temp git repo, make two branches that both append
to the same file, merge, and check the result.

Run with pytest:        python -m pytest -q
or without pytest:      python tests/test_drivers.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DRIVER = os.path.join(ROOT, "drivers", "keyed_merge.py")
RESOLVER = os.path.join(ROOT, "drivers", "resolve_append_conflicts.py")
JSON_CLI = os.path.join(ROOT, "drivers", "merge_json_records.py")

KINDS = ["table", "bullet", "csv", "slug", "section", "pointer", "json"]


def _fwd(p):
    return p.replace("\\", "/")


def _rmtree(path):
    """Remove a temp repo. Git's object files are read-only, and on Windows a plain
    rmtree(ignore_errors=True) silently leaves the whole folder behind."""
    import stat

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
    def __init__(self, drivers=True):
        self.dir = tempfile.mkdtemp(prefix="keyedmerge-")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.com")
        self.git("config", "user.name", "Test")
        self.git("config", "core.autocrlf", "false")
        self.git("config", "commit.gpgsign", "false")
        if drivers:
            for kind in KINDS:
                name = "keyed" + {"table": "table", "bullet": "bullets", "csv": "csv", "slug": "slugs",
                                  "section": "sections", "pointer": "pointers", "json": "json"}[kind]
                cmd = '"%s" "%s" --kind=%s %%O %%A %%B %%L %%P' % (_fwd(sys.executable), _fwd(DRIVER), kind)
                self.git("config", "merge.%s.driver" % name, cmd)

    def git(self, *args, check=True):
        r = subprocess.run(["git", "-C", self.dir] + list(args), capture_output=True, text=True)
        if check and r.returncode != 0:
            raise AssertionError("git %s failed: %s %s" % (" ".join(args), r.stdout, r.stderr))
        return r

    def write(self, rel, text):
        p = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)

    def read(self, rel):
        with open(os.path.join(self.dir, rel), encoding="utf-8", newline="") as fh:
            return fh.read()

    def commit(self, msg, date=None):
        self.git("add", "-A")
        env = dict(os.environ)
        if date:
            env["GIT_COMMITTER_DATE"] = date
            env["GIT_AUTHOR_DATE"] = date
        r = subprocess.run(["git", "-C", self.dir, "commit", "-q", "-m", msg], capture_output=True,
                           text=True, env=env)
        assert r.returncode == 0, r.stderr

    def cleanup(self):
        _rmtree(self.dir)


def scenario(path, base, ours, theirs, attr=None, drivers=True, extra_files=None):
    """base on main; `theirs` on branch `side`; `ours` on main; merge side into main.
    Returns (repo, merge returncode)."""
    repo = Repo(drivers=drivers)
    if attr:
        repo.write(".gitattributes", "%s merge=%s\n" % (path, attr))
    for rel, text in (extra_files or {}).items():
        repo.write(rel, text)
    repo.write(path, base)
    repo.commit("base", "2026-01-01T10:00:00+00:00")
    repo.git("checkout", "-q", "-b", "side")
    repo.write(path, theirs)
    repo.commit("theirs", "2026-01-02T10:00:00+00:00")
    repo.git("checkout", "-q", "main")
    repo.write(path, ours)
    repo.commit("ours", "2026-01-03T10:00:00+00:00")
    r = repo.git("merge", "--no-edit", "side", check=False)
    return repo, r.returncode


def has_markers(text):
    return "<<<<<<<" in text or ">>>>>>>" in text


# ---------------------------------------------------------------- driver probe

def test_supports_probe():
    for kind in KINDS:
        assert subprocess.run([sys.executable, DRIVER, "--supports=" + kind]).returncode == 0
    assert subprocess.run([sys.executable, DRIVER, "--supports=nope"],
                          capture_output=True).returncode == 2


def test_bad_option_is_rejected():
    r = subprocess.run([sys.executable, DRIVER, "--kind=table", "--typo=1", "a", "b", "c"],
                       capture_output=True)
    assert r.returncode == 2


# ---------------------------------------------------------------- table

TABLE_BASE = "# Tools\n\n| Tool | What |\n|---|---|\n| lint | checks style |\n| fmt | formats code |\n"


def test_table_both_append_keeps_both():
    ours = TABLE_BASE + "| build | builds the site |\n"
    theirs = TABLE_BASE + "| deploy | ships the site |\n"
    repo, rc = scenario("tools.md", TABLE_BASE, ours, theirs, "keyedtable")
    try:
        out = repo.read("tools.md")
        assert rc == 0, out
        assert not has_markers(out)
        assert out == TABLE_BASE + "| build | builds the site |\n| deploy | ships the site |\n"
    finally:
        repo.cleanup()


def test_table_edit_plus_append_does_not_duplicate():
    """The case `merge=union` gets wrong: one side edits a row and appends, the
    other appends. The edited row must appear once, edited."""
    ours = TABLE_BASE.replace("checks style", "checks style and types") + "| build | builds |\n"
    theirs = TABLE_BASE + "| deploy | ships |\n"
    repo, rc = scenario("tools.md", TABLE_BASE, ours, theirs, "keyedtable")
    try:
        out = repo.read("tools.md")
        assert rc == 0, out
        assert out.count("| lint |") == 1
        assert "checks style and types" in out
        assert "| build |" in out and "| deploy |" in out
    finally:
        repo.cleanup()


def test_table_declines_same_row_edited_both_sides():
    ours = TABLE_BASE.replace("checks style", "checks style (strict)") + "| build | builds |\n"
    theirs = TABLE_BASE.replace("checks style", "checks style (loose)") + "| deploy | ships |\n"
    repo, rc = scenario("tools.md", TABLE_BASE, ours, theirs, "keyedtable")
    try:
        assert rc != 0
        assert has_markers(repo.read("tools.md"))
    finally:
        repo.cleanup()


def test_table_declines_row_added_both_sides_with_same_key():
    ours = TABLE_BASE + "| build | builds the site |\n"
    theirs = TABLE_BASE + "| build | builds the docs |\n"
    repo, rc = scenario("tools.md", TABLE_BASE, ours, theirs, "keyedtable")
    try:
        assert rc != 0
        assert has_markers(repo.read("tools.md"))
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- bullet

LOG_BASE = "# Decisions\n\n- **2026-01-01** - Use Postgres.\n- **2025-12-20** - Ship weekly.\n\n## Notes\n"


def test_bullet_new_entries_go_to_head():
    ours = LOG_BASE.replace("# Decisions\n\n", "# Decisions\n\n- **2026-01-03** - Add a cache.\n")
    theirs = LOG_BASE.replace("# Decisions\n\n", "# Decisions\n\n- **2026-01-02b** - Drop the cron job.\n")
    repo, rc = scenario("decisions.md", LOG_BASE, ours, theirs, "keyedbullets")
    try:
        out = repo.read("decisions.md")
        assert rc == 0, out
        lines = out.splitlines()
        assert lines[2] == "- **2026-01-03** - Add a cache."
        assert lines[3] == "- **2026-01-02b** - Drop the cron job."
        assert lines[4] == "- **2026-01-01** - Use Postgres."
    finally:
        repo.cleanup()


def test_bullet_ignores_prose_bullets():
    """A plain prose bullet is skeleton, not a row: two different prose edits decline."""
    base = "# Notes\n\n- first point\n"
    ours = "# Notes\n\n- first point, extended\n"
    theirs = "# Notes\n\n- first point, reworded\n"
    repo, rc = scenario("notes.md", base, ours, theirs, "keyedbullets")
    try:
        assert rc != 0
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- csv

CSV_BASE = "id,name,status,note\n1,alpha,open,\n2,beta,open,\n"


def test_csv_field_level_merge_on_same_row():
    ours = "id,name,status,note\n1,alpha,closed,\n2,beta,open,\n3,gamma,open,\n"
    theirs = 'id,name,status,note\n1,alpha,open,"called, left a message"\n2,beta,open,\n4,delta,open,\n'
    repo, rc = scenario("rows.csv", CSV_BASE, ours, theirs, "keyedcsv")
    try:
        out = repo.read("rows.csv")
        assert rc == 0, out
        assert '1,alpha,closed,"called, left a message"' in out
        assert "3,gamma" in out and "4,delta" in out
    finally:
        repo.cleanup()


def test_csv_no_final_newline_keeps_appended_rows_apart():
    """A file whose last row has no final newline, with a row appended on each side.
    The appended rows must each get their own line, not be glued onto one."""
    base = "id,name,status,note\n1,alpha,open,\n2,beta,open,"
    ours = base + "\n3,gamma,open,"
    theirs = base + "\n4,delta,open,"
    repo, rc = scenario("rows.csv", base, ours, theirs, "keyedcsv")
    try:
        out = repo.read("rows.csv")
        assert rc == 0, out
        assert "3,gamma,open," in out.splitlines() and "4,delta,open," in out.splitlines(), out
    finally:
        repo.cleanup()


def test_csv_declines_same_column_both_sides():
    ours = "id,name,status,note\n1,alpha,closed,\n2,beta,open,\n"
    theirs = "id,name,status,note\n1,alpha,won,\n2,beta,open,\n"
    repo, rc = scenario("rows.csv", CSV_BASE, ours, theirs, "keyedcsv")
    try:
        assert rc != 0
        assert has_markers(repo.read("rows.csv"))
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- slug

SLUG_BASE = "# Pinned\n\nkeep-tests-green\nnever-commit-secrets\n"


def test_slug_comment_edit_wins_once():
    ours = SLUG_BASE.replace("keep-tests-green", "keep-tests-green  # CI blocks merges") + "small-commits\n"
    theirs = SLUG_BASE + "review-before-push\n"
    repo, rc = scenario("pinned.txt", SLUG_BASE, ours, theirs, "keyedslugs")
    try:
        out = repo.read("pinned.txt")
        assert rc == 0, out
        assert out.count("keep-tests-green") == 1
        assert "# CI blocks merges" in out
        assert "small-commits" in out and "review-before-push" in out
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- section

SEC_BASE = ("# Tasks\n\n"
            "### T-1 - Set up CI\n\nRun tests on push.\n\n"
            "### T-2 - Write docs\n\nCover install.\n")


def test_section_retitle_and_new_blocks():
    ours = SEC_BASE.replace("### T-1 - Set up CI", "### T-1 - Set up CI (DONE)") + \
        "\n### T-3 - Add caching\n\nCache deps.\n"
    theirs = SEC_BASE + "\n### T-4 - Add a badge\n\nShow CI status.\n"
    repo, rc = scenario("tasks.md", SEC_BASE, ours, theirs, "keyedsections")
    try:
        out = repo.read("tasks.md")
        assert rc == 0, out
        assert "### T-1 - Set up CI (DONE)" in out
        assert out.count("### T-1") == 1
        assert out.index("### T-3") < out.index("### T-4")
    finally:
        repo.cleanup()


def test_section_declines_same_block_edited_both_sides():
    ours = SEC_BASE.replace("Cover install.", "Cover install and upgrade.")
    theirs = SEC_BASE.replace("Cover install.", "Cover install on Windows.")
    repo, rc = scenario("tasks.md", SEC_BASE, ours, theirs, "keyedsections")
    try:
        assert rc != 0
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- pointer

PTR_BASE = ("# Index\n\n"
            "- [Run tests first](run-tests-first.md) - before any push\n"
            "- [Small commits](small-commits.md) - one change each\n")


def test_pointer_rewrite_and_add():
    ours = PTR_BASE.replace("before any push", "before any push or release")
    theirs = PTR_BASE + "- [Pin versions](pin-versions.md) - exact versions in CI\n"
    repo, rc = scenario("INDEX.md", PTR_BASE, ours, theirs, "keyedpointers")
    try:
        out = repo.read("INDEX.md")
        assert rc == 0, out
        assert out.count("(run-tests-first.md)") == 1
        assert "before any push or release" in out
        assert "(pin-versions.md)" in out
    finally:
        repo.cleanup()


def test_pointer_declines_both_rewrite_same_target():
    ours = PTR_BASE.replace("one change each", "one logical change each")
    theirs = PTR_BASE.replace("one change each", "small and focused")
    repo, rc = scenario("INDEX.md", PTR_BASE, ours, theirs, "keyedpointers")
    try:
        assert rc != 0
        assert has_markers(repo.read("INDEX.md"))
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- json

SPEC = {"paths": {"data/tasks.json": {"collections": {"tasks": "id"},
                                       "recompute": {"count": "count:tasks", "updated": "max"}}}}


def _doc(tasks, updated):
    return json.dumps({"updated": updated, "count": len(tasks), "tasks": tasks}, indent=2) + "\n"


def test_json_records_merge():
    base = _doc([{"id": "a", "done": False}], "2026-01-01")
    ours = _doc([{"id": "a", "done": True}, {"id": "b", "done": False}], "2026-01-03")
    theirs = _doc([{"id": "a", "done": False}, {"id": "c", "done": False}], "2026-01-02")
    repo, rc = scenario("data/tasks.json", base, ours, theirs, "keyedjson",
                        extra_files={".keyed-json.json": json.dumps(SPEC)})
    try:
        out = json.loads(repo.read("data/tasks.json"))
        assert rc == 0
        assert [t["id"] for t in out["tasks"]] == ["a", "b", "c"]
        assert out["tasks"][0]["done"] is True
        assert out["count"] == 3
        assert out["updated"] == "2026-01-03"
    finally:
        repo.cleanup()


def test_json_declines_same_record_changed_both_sides():
    base = _doc([{"id": "a", "owner": "x"}], "2026-01-01")
    ours = _doc([{"id": "a", "owner": "y"}], "2026-01-02")
    theirs = _doc([{"id": "a", "owner": "z"}], "2026-01-02")
    repo, rc = scenario("data/tasks.json", base, ours, theirs, "keyedjson",
                        extra_files={".keyed-json.json": json.dumps(SPEC)})
    try:
        assert rc != 0
    finally:
        repo.cleanup()


def test_json_declines_unlisted_path():
    base = _doc([{"id": "a"}], "2026-01-01")
    ours = _doc([{"id": "a"}, {"id": "b"}], "2026-01-02")
    theirs = _doc([{"id": "a"}, {"id": "c"}], "2026-01-02")
    repo, rc = scenario("other.json", base, ours, theirs, "keyedjson",
                        extra_files={".keyed-json.json": json.dumps(SPEC)})
    try:
        assert rc != 0
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- direct call, no repo

def test_driver_direct_decline_leaves_markers():
    d = tempfile.mkdtemp(prefix="keyeddirect-")
    try:
        paths = {}
        for name, text in (("base", TABLE_BASE),
                           ("ours", TABLE_BASE.replace("formats code", "formats Python")),
                           ("theirs", TABLE_BASE.replace("formats code", "formats Go"))):
            paths[name] = os.path.join(d, name)
            with open(paths[name], "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
        r = subprocess.run([sys.executable, DRIVER, "--kind=table", paths["base"], paths["ours"],
                            paths["theirs"], "7", "tools.md"], capture_output=True, cwd=d)
        assert r.returncode != 0
        with open(paths["ours"], encoding="utf-8") as fh:
            assert has_markers(fh.read())
    finally:
        _rmtree(d)


# ---------------------------------------------------------------- post-merge resolver

def run_resolver(repo, *args):
    return subprocess.run([sys.executable, RESOLVER] + list(args), cwd=repo.dir,
                          capture_output=True, text=True)


def test_resolver_keeps_both_new_entries():
    """No driver installed: plain git conflicts, then the resolver keeps both."""
    base = "# Log\n\n- **2026-01-01** - First.\n"
    ours = "# Log\n\n- **2026-01-03** - Ours.\n  - a sub-item\n- **2026-01-01** - First.\n"
    theirs = "# Log\n\n- **2026-01-02** - Theirs.\n- **2026-01-01** - First.\n"
    repo, rc = scenario("log.md", base, ours, theirs, drivers=False)
    try:
        assert rc != 0
        r = run_resolver(repo)
        assert r.returncode == 0, r.stderr
        out = repo.read("log.md")
        assert not has_markers(out)
        assert out == ("# Log\n\n- **2026-01-03** - Ours.\n  - a sub-item\n"
                       "- **2026-01-02** - Theirs.\n- **2026-01-01** - First.\n")
        assert repo.git("diff", "--name-only", "--diff-filter=U").stdout.strip() == ""
    finally:
        repo.cleanup()


def test_resolver_declines_and_changes_nothing_on_edit_edit():
    base = "# Log\n\n- **2026-01-01** - First.\n"
    ours = "# Log\n\n- **2026-01-01** - First, revised by us.\n"
    theirs = "# Log\n\n- **2026-01-01** - First, revised by them.\n"
    repo, rc = scenario("log.md", base, ours, theirs, drivers=False)
    try:
        assert rc != 0
        before = repo.read("log.md")
        r = run_resolver(repo)
        assert r.returncode == 1
        assert repo.read("log.md") == before
    finally:
        repo.cleanup()


def test_resolver_all_or_nothing():
    """One resolvable file and one unresolvable file: nothing is touched."""
    repo = Repo(drivers=False)
    try:
        repo.write("log.md", "# Log\n\n- **2026-01-01** - First.\n")
        repo.write("code.py", "x = 1\n")
        repo.commit("base")
        repo.git("checkout", "-q", "-b", "side")
        repo.write("log.md", "# Log\n\n- **2026-01-02** - Theirs.\n- **2026-01-01** - First.\n")
        repo.write("code.py", "x = 2\n")
        repo.commit("theirs")
        repo.git("checkout", "-q", "main")
        repo.write("log.md", "# Log\n\n- **2026-01-03** - Ours.\n- **2026-01-01** - First.\n")
        repo.write("code.py", "x = 3\n")
        repo.commit("ours")
        assert repo.git("merge", "--no-edit", "side", check=False).returncode != 0
        before = repo.read("log.md")
        r = run_resolver(repo)
        assert r.returncode == 1
        assert repo.read("log.md") == before
    finally:
        repo.cleanup()


TAIL_BASE = "# Notes on caching\n\nUse a short TTL.\n"


def test_resolver_tail_append():
    ours = TAIL_BASE + "\n---\n\n## Update\n\nWarm the cache on deploy.\n"
    theirs = TAIL_BASE + "\n---\n\n## Another update\n\nNever cache auth responses.\n"
    repo, rc = scenario("caching.md", TAIL_BASE, ours, theirs, drivers=False)
    try:
        assert rc != 0
        r = run_resolver(repo)
        assert r.returncode == 0, r.stderr
        out = repo.read("caching.md")
        assert not has_markers(out)
        assert "Warm the cache on deploy." in out and "Never cache auth responses." in out
        assert out.index("Warm the cache") < out.index("Never cache auth")
    finally:
        repo.cleanup()


def test_resolver_tail_append_declines_shared_content():
    """Both sides added the same line, but in different places. Keep-both would
    print it twice, so the resolver must decline."""
    ours = TAIL_BASE + "\nOurs only.\nSame line on both sides.\nMore of ours.\n"
    theirs = TAIL_BASE + "\nSame line on both sides.\nTheirs only.\n"
    repo, rc = scenario("caching.md", TAIL_BASE, ours, theirs, drivers=False)
    try:
        assert rc != 0
        assert run_resolver(repo).returncode == 1
    finally:
        repo.cleanup()


def test_resolver_tail_append_declines_minted_ordinal():
    ours = TAIL_BASE + "\nThe fourth rule: log every cache miss.\n"
    theirs = TAIL_BASE + "\nThe fourth rule: expire on write.\n"
    repo, rc = scenario("caching.md", TAIL_BASE, ours, theirs, drivers=False)
    try:
        assert rc != 0
        assert run_resolver(repo).returncode == 1
    finally:
        repo.cleanup()


def resolver_case(path, base, ours, theirs, want, expect=None):
    """Plain git merge (no drivers), then the resolver. want is 'resolve' or 'decline'.
    A decline must exit 1 and leave the conflicted file byte for byte as it was."""
    repo, rc = scenario(path, base, ours, theirs, drivers=False)
    try:
        assert rc != 0, "git merged cleanly, so nothing was tested"
        before = repo.read(path)
        r = run_resolver(repo)
        if want == "resolve":
            assert r.returncode == 0, r.stderr
            out = repo.read(path)
            assert not has_markers(out)
            if expect is not None:
                assert out == expect, out
            assert repo.git("diff", "--name-only", "--diff-filter=U").stdout.strip() == ""
        else:
            assert r.returncode == 1, r.stderr
            assert repo.read(path) == before
    finally:
        repo.cleanup()


# ---------------------------------------------------------------- shape 4: clean edits elsewhere

IDX_LINES = "".join("- [Note %d](note-%d.md) - index line number %d.\n" % (i, i, i)
                    for i in range(1, 16))
IDX = "# Notes index\n\n> A banner both sides leave alone.\n\n" + IDX_LINES
IDX_OURS_ADD = "- [Retry budget](retry-budget.md) - how many retries a job gets.\n" \
               "- [Log format](log-format.md) - one JSON object per line.\n"
IDX_THEIRS_ADD = "- [Feature flags](feature-flags.md) - default off, removed after launch.\n"
IDX_E3 = IDX.replace("index line number 3.", "an EDITED index line 3.")
IDX_E9 = IDX.replace("index line number 9.", "an EDITED index line 9.")
IDX_LAST = "- [Note 15](note-15.md) - index line number 15.\n"


def test_tail_append_survives_ours_clean_edit_above():
    resolver_case("index.md", IDX, IDX_E3 + IDX_OURS_ADD, IDX + IDX_THEIRS_ADD, "resolve",
                  expect=IDX_E3 + IDX_OURS_ADD + IDX_THEIRS_ADD)


def test_tail_append_survives_theirs_clean_edit_above():
    resolver_case("index.md", IDX, IDX + IDX_OURS_ADD, IDX_E3 + IDX_THEIRS_ADD, "resolve",
                  expect=IDX_E3 + IDX_OURS_ADD + IDX_THEIRS_ADD)


def test_tail_append_survives_clean_edit_crlf():
    crlf = lambda s: s.replace("\n", "\r\n")  # noqa: E731
    resolver_case("index.md", crlf(IDX), crlf(IDX + IDX_OURS_ADD), crlf(IDX_E3 + IDX_THEIRS_ADD),
                  "resolve", expect=crlf(IDX_E3 + IDX_OURS_ADD + IDX_THEIRS_ADD))


def test_tail_append_survives_clean_edits_on_both_sides():
    resolver_case("index.md", IDX, IDX_E3 + IDX_OURS_ADD, IDX_E9 + IDX_THEIRS_ADD, "resolve",
                  expect=IDX_E3.replace("index line number 9.", "an EDITED index line 9.")
                  + IDX_OURS_ADD + IDX_THEIRS_ADD)


def test_tail_append_declines_overlapping_edit_above():
    """The same line edited two ways is a second conflict region: decline."""
    resolver_case("index.md", IDX, IDX_E3 + IDX_OURS_ADD,
                  IDX.replace("index line number 3.", "a DIFFERENT edit of 3.") + IDX_THEIRS_ADD,
                  "decline")


def test_tail_append_clean_edit_does_not_excuse_shared_content():
    shared = "- [Shared](shared.md) - added the same way by both sides.\n"
    resolver_case("index.md", IDX, IDX_E3 + IDX_OURS_ADD + shared, IDX + IDX_THEIRS_ADD + shared,
                  "decline")


def test_tail_append_declines_edit_of_last_base_line():
    """Theirs edits the line right above the append. Git folds it into the region, and a
    plain keep-both would ship both the old and the edited line."""
    resolver_case("index.md", IDX, IDX + IDX_OURS_ADD,
                  IDX.replace(IDX_LAST, IDX_LAST.replace("number 15", "EDITED 15")) + IDX_THEIRS_ADD,
                  "decline")


def test_tail_append_declines_both_edit_last_base_line():
    resolver_case("index.md", IDX,
                  IDX.replace(IDX_LAST, IDX_LAST.replace("number 15", "OURS 15")) + IDX_OURS_ADD,
                  IDX.replace(IDX_LAST, IDX_LAST.replace("number 15", "THEIRS 15")) + IDX_THEIRS_ADD,
                  "decline")


BLK_BASE = "# Tasks\n\n### T-1 - first task\nbody one\n---\n\n"
BLK_OURS = "### T-2 - ours\nbody two\n"
BLK_THEIRS = "### T-3 - theirs\nbody three\n"


def test_tail_append_repeats_the_separator():
    resolver_case("tasks.md", BLK_BASE, BLK_BASE + BLK_OURS, BLK_BASE + BLK_THEIRS, "resolve",
                  expect=BLK_BASE + BLK_OURS + "---\n\n" + BLK_THEIRS)


def test_tail_append_repeats_the_separator_crlf():
    crlf = lambda s: s.replace("\n", "\r\n")  # noqa: E731
    resolver_case("tasks.md", crlf(BLK_BASE), crlf(BLK_BASE + BLK_OURS), crlf(BLK_BASE + BLK_THEIRS),
                  "resolve", expect=crlf(BLK_BASE + BLK_OURS + "---\n\n" + BLK_THEIRS))


def test_tail_append_no_extra_separator_when_theirs_has_one():
    resolver_case("tasks.md", BLK_BASE, BLK_BASE + BLK_OURS,
                  BLK_BASE + "---\n\n" + BLK_THEIRS, "resolve",
                  expect=BLK_BASE + BLK_OURS + "---\n\n" + BLK_THEIRS)


def _resolver_module():
    import importlib.util
    spec = importlib.util.spec_from_file_location("resolver_under_test", RESOLVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_residual_proof_directly():
    """The proof called on inputs an honest merge never produces, so each refusal runs."""
    proof = _resolver_module()._residual_is_other_sides_clean_edits
    base = ["a", "b", "c", "d", "e", "f"]
    side = base + ["OURS"]
    other = ["a", "B!", "c", "d", "e", "f", "THEIRS"]
    # the other side's own hunk: accepted
    assert proof(base, side, ["a", "B!", "c", "d", "e", "f", "OURS"], other, 6) is None
    # a difference the other side never made: refused
    assert proof(base, side, ["a", "X?", "c", "d", "e", "f", "OURS"], other, 6) is not None
    # a difference right next to the region: refused
    assert proof(base, side, ["a", "b", "c", "d", "e", "F!", "OURS"],
                 ["a", "b", "c", "d", "e", "F!", "THEIRS"], 6) is not None
    # a line this side itself changed from the base: refused
    assert proof(base, ["a", "b2", "c", "d", "e", "f", "OURS"],
                 ["a", "B!", "c", "d", "e", "f", "OURS"], other, 6) is not None


# ---------------------------------------------------------------- shape 5: same code fix

PY_BASE = "import os\nimport shutil\n\nD = os.environ.get('WORK', '.')\nprint(D)\n"
PY_FIX = "__import__('atexit').register(shutil.rmtree, D, True)\n"
PY_OURS = PY_BASE.replace("print(D)\n", "# ours: clean up the work folder at exit\n" + PY_FIX + "print(D)\n")
PY_THEIRS = PY_BASE.replace("print(D)\n", "# theirs: remove it even when a run fails\n" + PY_FIX + "print(D)\n")


def test_same_code_fix_takes_ours():
    resolver_case("pkg/mod.py", PY_BASE, PY_OURS, PY_THEIRS, "resolve", expect=PY_OURS)


def test_same_code_fix_crlf():
    crlf = lambda s: s.replace("\n", "\r\n")  # noqa: E731
    resolver_case("pkg/mod.py", crlf(PY_BASE), crlf(PY_OURS), crlf(PY_THEIRS), "resolve",
                  expect=crlf(PY_OURS))


def test_same_code_fix_declines_code_difference():
    resolver_case("pkg/mod.py", PY_BASE, PY_OURS, PY_THEIRS.replace("D, True", "D, False"), "decline")


def test_same_code_fix_declines_hash_inside_a_string():
    """A '#' line inside a triple-quoted string is a STRING token, not a comment."""
    base = "S = '''\n# a\n'''\n"
    resolver_case("pkg/mod.py", base, base.replace("# a", "# b") + "x = 1\n",
                  base.replace("# a", "# c") + "x = 1\n", "decline")


def test_same_code_fix_declines_comment_only_rewrites():
    resolver_case("pkg/mod.py", "# old comment\nx = 1\n", "# ours wording\nx = 1\n",
                  "# theirs wording\nx = 1\n", "decline")


def test_same_code_fix_declines_non_python_file():
    resolver_case("pkg/mod.js", "let a = 1;\n", "// ours\nlet b = 2;\nlet a = 1;\n",
                  "// theirs\nlet b = 2;\nlet a = 1;\n", "decline")


# ---------------------------------------------------------------- shape 6: table rows mid-file

TB_HEAD = "# Service notes\n\n## Changes\n\n| Key | Change | Owner |\n|---|---|---|\n"
TB_ROWS = "| 2026-03-10b | moved the queue to a new host | ops |\n| 2026-03-01a | first release | dev |\n"
TB_TAIL = "\n## Contacts\n\nAsk in the team channel.\n"
TB_BASE = TB_HEAD + TB_ROWS + TB_TAIL
ROW_A = "| 2026-03-12a | added a health check | ops |\n"
ROW_F = "| 2026-03-12f | raised the timeout | dev |\n"
ROW_C = "| 2026-03-12c | pinned the runtime | dev |\n"
TB_OURS = TB_HEAD + ROW_A + TB_ROWS + TB_TAIL
TB_THEIRS = TB_HEAD + ROW_F + ROW_C + TB_ROWS + TB_TAIL


def test_table_rows_newest_first():
    resolver_case("notes.md", TB_BASE, TB_OURS, TB_THEIRS, "resolve",
                  expect=TB_HEAD + ROW_F + ROW_C + ROW_A + TB_ROWS + TB_TAIL)


def test_table_rows_crlf():
    crlf = lambda s: s.replace("\n", "\r\n")  # noqa: E731
    resolver_case("notes.md", crlf(TB_BASE), crlf(TB_OURS), crlf(TB_THEIRS), "resolve",
                  expect=crlf(TB_HEAD + ROW_F + ROW_C + ROW_A + TB_ROWS + TB_TAIL))


def test_table_rows_oldest_first_keeps_ours_then_theirs():
    """A table that grows at the bottom, with a bare date on both sides (allowed)."""
    head = "## Ideas\n\n| Date | Idea | Size |\n|---|---|---|\n| 2026-03-01 | a CLI flag | S |\n"
    tail = "\n## Shipped\n\n| Date | What |\n|---|---|\n| 2026-02-01 | v1 |\n"
    ours_row = "| 2026-03-05 | a config file | M |\n"
    theirs_row = "| 2026-03-05 | a plugin hook | L |\n"
    resolver_case("ideas.md", head + tail, head + ours_row + tail, head + theirs_row + tail,
                  "resolve", expect=head + ours_row + theirs_row + tail)


def test_table_rows_declines_same_lettered_key_both_sides():
    resolver_case("notes.md", TB_BASE, TB_OURS,
                  TB_HEAD + ROW_A.replace("added a health check", "something else") + TB_ROWS + TB_TAIL,
                  "decline")


def test_table_rows_declines_key_already_in_table():
    resolver_case("notes.md", TB_BASE, TB_OURS,
                  TB_HEAD + "| 2026-03-10b | a second 2026-03-10b | dev |\n" + TB_ROWS + TB_TAIL, "decline")


def test_table_rows_declines_non_row_line():
    resolver_case("notes.md", TB_BASE, TB_OURS,
                  TB_HEAD + ROW_F + "a stray line of prose\n" + TB_ROWS + TB_TAIL, "decline")


def test_table_rows_declines_row_edited_both_sides():
    resolver_case("notes.md", TB_BASE, TB_BASE.replace("first release", "first release, edited by us"),
                  TB_BASE.replace("first release", "first release, edited by them"), "decline")


def test_table_rows_declines_column_count_mismatch():
    resolver_case("notes.md", TB_BASE, TB_OURS,
                  TB_HEAD + "| 2026-03-12f | raised the timeout | dev | extra |\n" + TB_ROWS + TB_TAIL,
                  "decline")


# ---------------------------------------------------------------- hand JSON resolution

def test_merge_json_records_cli():
    base = _doc([{"id": "a", "done": False}], "2026-01-01")
    ours = _doc([{"id": "a", "done": False}, {"id": "b", "done": False}], "2026-01-03")
    theirs = _doc([{"id": "a", "done": True}, {"id": "c", "done": False}], "2026-01-02")
    repo, rc = scenario("tasks.json", base, ours, theirs, drivers=False)
    try:
        assert rc != 0
        r = subprocess.run([sys.executable, JSON_CLI, "tasks.json", "--collection", "tasks", "--id", "id",
                            "--recompute", "count=count", "--recompute", "updated=max"],
                           cwd=repo.dir, capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
        out = json.loads(repo.read("tasks.json"))
        assert [t["id"] for t in out["tasks"]] == ["a", "b", "c"]
        assert out["tasks"][0]["done"] is True
        assert out["count"] == 3 and out["updated"] == "2026-01-03"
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
    print("\n%d passed, %d failed" % (len(tests) - failed, failed))
    sys.exit(1 if failed else 0)
