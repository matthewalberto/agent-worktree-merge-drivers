"""Pick the next item from a shared work queue that no other agent session has claimed.

Several agent sessions, each in its own git worktree, take items from one queue
file. Before a session starts on an item, this script reads what every other
unmerged worktree branch is already doing, and returns only items nobody else
holds. It never writes anything: no queue edits, no commits, no refs. It is
read-only, so running it is always safe.

The queue is a CSV file, or a JSON list of objects (or an object with an "items"
list). Each item has a key, and optionally a parent key, a list of linked keys
and a status. Defaults: columns key, parent, links, status; an item is open when
its status is "todo" or empty.

How a branch claims an item (any one is enough):

  1. Work path (diff based). The branch changes a file under a work folder
     whose first path part is the key: work/DOC-3/draft.md or work/DOC-3.md.
     The folder is --work-dir (default "work"; repeat the flag for more).
  2. Commit trailer (explicit). A commit on the branch has a line such as
     "Claims: DOC-3, DOC-4". The word is --trailer (default "Claims").
  3. Claims file (explicit, by hand). --claims-file names a CSV with a key
     column and an optional "by" column, for work happening outside git.
  4. Queue status. An item whose status is in --busy-status (default
     "in-progress") counts as in flight.

A branch is ignored when it is already merged into the base branch or into the
current branch, so a finished sibling stops blocking. A path or trailer counts
only if the branch added it relative to BOTH the base and the current branch,
so a sibling that merged this branch does not block this branch's own items.

Items form FAMILIES: an item and its parent, plus every declared link, joined
transitively (union-find). If any member of a family is in flight, the whole
family is unavailable, so two sessions never split one piece of work.

Usage:
  python tools/next_work_item.py                      # the next available item
  python tools/next_work_item.py --list               # every available item
  python tools/next_work_item.py --json               # machine-readable result
  python tools/next_work_item.py --queue tasks.json --base develop --work-dir docs/work

Exit codes: 0 an item is available, 1 nothing is available, 2 error.
Needs Python 3.10+ and git. Standard library only.
"""

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys

SPLIT = re.compile(r"[,;\s]+")


class GitError(RuntimeError):
    pass


def git(repo, *args, check=True):
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    if check and r.returncode != 0:
        raise GitError("git %s failed: %s" % (" ".join(args), r.stderr.strip()))
    return r


def is_ancestor(repo, a, b):
    return git(repo, "merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def split_keys(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    return [k for k in SPLIT.split(str(value)) if k]


# ---------------------------------------------------------------- queue

def load_queue(text, path):
    """Rows as a list of dicts, in file order."""
    if path.lower().endswith(".json"):
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("items", [])
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise ValueError("%s: expected a JSON list of objects or {\"items\": [...]}" % path)
        return data
    return list(csv.DictReader(io.StringIO(text)))


def read_queue(repo, path, ref):
    if ref:
        r = git(repo, "show", "%s:%s" % (ref, path.replace("\\", "/")), check=False)
        if r.returncode != 0:
            raise GitError("cannot read %s from %s: %s" % (path, ref, r.stderr.strip()))
        text = r.stdout
    else:
        full = path if os.path.isabs(path) else os.path.join(repo, path)
        with open(full, encoding="utf-8-sig", newline="") as fh:
            text = fh.read()
    return load_queue(text, path)


# ---------------------------------------------------------------- claims

def worktree_branches(repo):
    out = git(repo, "worktree", "list", "--porcelain").stdout
    return [ln.split("refs/heads/", 1)[1] for ln in out.splitlines()
            if ln.startswith("branch refs/heads/")]


def local_branches(repo):
    return git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout.split()


def path_keys(paths, work_dirs, keys):
    """{key: first path that claims it} for paths under a work folder."""
    found = {}
    dirs = [d.replace("\\", "/").strip("/") + "/" for d in work_dirs]
    for p in paths:
        for d in dirs:
            if not p.startswith(d):
                continue
            first = p[len(d):].split("/", 1)[0]
            stem = first.rsplit(".", 1)[0] if "." in first else first
            for cand in (first, stem):
                if cand in keys:
                    found.setdefault(cand, p)
                    break
    return found


def branch_claims(repo, branch, base, work_dirs, trailer, keys):
    """{key: reason} for one sibling branch."""
    claims = {}

    def changed(against):
        r = git(repo, "diff", "--name-only", "%s...%s" % (against, branch), check=False)
        return set(r.stdout.splitlines()) if r.returncode == 0 else set()

    # A path counts only if the branch changed it against both the base and HEAD.
    paths = sorted(changed(base) & changed("HEAD"))
    for k, p in path_keys(paths, work_dirs, keys).items():
        claims[k] = "claimed by branch %s (changed %s)" % (branch, p)

    # Trailers from commits on the branch that neither the base nor HEAD has.
    log = git(repo, "log", "--format=%B%x00", branch, "--not", base, "HEAD", check=False).stdout
    rx = re.compile(r"^\s*%s\s*:\s*(.+)$" % re.escape(trailer), re.I | re.M)
    for m in rx.finditer(log):
        for k in split_keys(m.group(1)):
            if k in keys:
                claims.setdefault(k, "claimed by branch %s (%s: trailer)" % (branch, trailer))
    return claims


def claims_file(path):
    found = {}
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for r in csv.DictReader(fh):
            k = (r.get("key") or "").strip()
            if k:
                found.setdefault(k, "claimed in %s by %s" % (os.path.basename(path),
                                                            (r.get("by") or "").strip() or "?"))
    return found


def in_flight(repo, rows, a):
    """{key: [reasons]} for every key some other session holds."""
    keys = {str(r.get(a.key_col, "")).strip() for r in rows} - {""}
    busy = {}

    def add(k, why):
        busy.setdefault(k, [])
        if why not in busy[k]:
            busy[k].append(why)

    me = git(repo, "branch", "--show-current").stdout.strip()
    branches = local_branches(repo) if a.all_branches else worktree_branches(repo)
    for b in branches:
        if b in (a.base, me):
            continue
        if is_ancestor(repo, b, a.base) or is_ancestor(repo, b, "HEAD"):
            continue   # merged: a finished sibling does not block
        for k, why in branch_claims(repo, b, a.base, a.work_dir, a.trailer, keys).items():
            add(k, why)
    if a.claims_file:
        p = a.claims_file if os.path.isabs(a.claims_file) else os.path.join(repo, a.claims_file)
        if os.path.exists(p):
            for k, why in claims_file(p).items():
                if k in keys:
                    add(k, why)
    for r in rows:
        st = str(r.get(a.status_col) or "").strip()
        if st and st in a.busy_status:
            add(str(r[a.key_col]).strip(), "status %s in the queue" % st)
    return busy


# ---------------------------------------------------------------- families

def families(rows, a):
    """{key: family root}: parent links and declared links joined by union-find."""
    keys = [str(r.get(a.key_col, "")).strip() for r in rows]
    known = set(keys) - {""}
    up = {k: k for k in known}

    def find(k):
        while up[k] != k:
            up[k] = up[up[k]]
            k = up[k]
        return k

    def union(x, y):
        if x in known and y in known:
            rx, ry = find(x), find(y)
            if rx != ry:
                up[rx] = ry

    for r, k in zip(rows, keys):
        if not k:
            continue
        for p in split_keys(r.get(a.parent_col)):
            union(k, p)
        for l in split_keys(r.get(a.links_col)):
            union(k, l)
    return {k: find(k) for k in known}


def decide(rows, busy, a):
    """(available rows, skipped [{key, reason}])."""
    fam = families(rows, a)
    held = {}   # family root -> (member key, reason) of the first busy member
    for r in rows:
        k = str(r.get(a.key_col, "")).strip()
        if k in busy:
            held.setdefault(fam[k], (k, busy[k][0]))
    avail, skipped = [], []
    for r in rows:
        k = str(r.get(a.key_col, "")).strip()
        if not k:
            continue
        st = str(r.get(a.status_col) or "").strip()
        if k in busy:
            skipped.append({"key": k, "reason": "; ".join(busy[k])})
        elif st not in a.open_status:
            skipped.append({"key": k, "reason": "status %s" % st})
        elif fam[k] in held:
            member, why = held[fam[k]]
            skipped.append({"key": k, "reason": "family of %s, %s" % (member, why)})
        else:
            avail.append(r)
    return avail, skipped


# ---------------------------------------------------------------- main

def parse(argv):
    ap = argparse.ArgumentParser(
        description="Read-only: print the next work-queue item no other worktree branch has claimed.")
    ap.add_argument("--repo", default=".", help="any folder inside the repo (default: here)")
    ap.add_argument("--queue", default="work-queue.csv", help="queue file, CSV or .json, relative to the repo root")
    ap.add_argument("--queue-ref", default="", help="read the queue from this ref (e.g. main) instead of the checkout")
    ap.add_argument("--base", default="main", help="base branch the work merges into (default main)")
    ap.add_argument("--work-dir", action="append", default=None,
                    help="folder whose sub-paths name the key being worked on (default work; repeatable)")
    ap.add_argument("--trailer", default="Claims", help="commit trailer word for explicit claims (default Claims)")
    ap.add_argument("--claims-file", default="", help="CSV of hand claims: key[,by]")
    ap.add_argument("--all-branches", action="store_true",
                    help="check every local branch, not only branches checked out in a worktree")
    ap.add_argument("--key-col", default="key")
    ap.add_argument("--parent-col", default="parent")
    ap.add_argument("--links-col", default="links")
    ap.add_argument("--status-col", default="status")
    ap.add_argument("--open-status", default="todo,", help="statuses that can be picked (default: todo or empty)")
    ap.add_argument("--busy-status", default="in-progress", help="statuses that count as in flight")
    ap.add_argument("--list", action="store_true", help="print every available item, not just the next")
    ap.add_argument("--json", action="store_true", help="print a JSON object instead of text")
    a = ap.parse_args(argv)
    a.work_dir = a.work_dir or ["work"]
    a.open_status = {s.strip() for s in a.open_status.split(",")}
    a.busy_status = {s.strip() for s in a.busy_status.split(",") if s.strip()}
    return a


def main(argv=None):
    a = parse(argv)
    try:
        repo = git(a.repo, "rev-parse", "--show-toplevel").stdout.strip()
        git(repo, "rev-parse", "--verify", "--quiet", a.base + "^{commit}")
        rows = read_queue(repo, a.queue, a.queue_ref)
        busy = in_flight(repo, rows, a)
    except (GitError, OSError, ValueError) as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    avail, skipped = decide(rows, busy, a)
    title = lambda r: str(r.get("title") or "")
    if a.json:
        print(json.dumps({"base": a.base, "next": avail[0] if avail else None,
                          "available": avail, "skipped": skipped,
                          "in_flight": busy}, indent=2))
    else:
        shown = avail if a.list else avail[:1]
        if not avail:
            print("nothing available")
        for r in shown:
            prefix = "" if a.list else "next: "
            print("%s%s  %s" % (prefix, r[a.key_col], title(r)))
        for s in skipped:
            print("  skipped %s: %s" % (s["key"], s["reason"]))
    return 0 if avail else 1


if __name__ == "__main__":
    sys.exit(main())
