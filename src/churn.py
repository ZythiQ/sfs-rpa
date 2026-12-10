from typing import Any
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

import csv
import os
import re
import shutil
import subprocess
import sys
import tempfile


class Churn:
  """
  Standard code churn and Meneely & Williams' interactive churn.
  """
  HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
  BHDR_RE = re.compile(r"^([0-9a-f]{40}) \d+ \d+ (\d+)")

  COMMIT_RE = "\x1e"
  FIELD_SEP = "\x1f"


  @staticmethod
  def __log(msg):
    """
    Prints a progress message to stderr.
    """
    print(msg, file=sys.stderr)


  @staticmethod
  def __git(repo, *args):
    """
    Runs a Git command in `repo` and returns stdout.
    """
    cmd = ["git", "-C", str(repo), "-c", "core.quotepath=off", *args]
    return subprocess.run(cmd, capture_output=True, check=True).stdout.decode("utf-8", "replace")


  @staticmethod
  def __canon(email):
    """
    Cannonicalizes an author email for comparison.
    """
    return email.strip().strip("<>").lower()


  @staticmethod
  def __blame_authors(repo, commit, path, hunks):
    """
    Returns the last author of each deleted line in the parent revision or None.
    """
    emails, counts, cur = {}, defaultdict(int), None
    args = ["blame", "--incremental"]

    for start, count in hunks:
      args += ["-L", f"{start},{start + count - 1}"]

    args += [f"{commit}^", "--", path]

    try: out = Churn.__git(repo, *args)
    except subprocess.CalledProcessError: return None

    for line in out.split("\n"):
      if (m := Churn.BHDR_RE.match(line)):
        cur = m[1]
        counts[cur] += int(m[2])

      elif line.startswith("author-mail "):
        emails[cur] = Churn.__canon(line[len("author-mail "):])

    return [emails.get(sha, "?") for sha, n in counts.items() for _ in range(n)]


  @staticmethod
  def __blame_task(repo, task):
    """
    Blames a (revision, path, file stats) task unless a file has no deletions.
    """
    r, p, f = task
    return Churn.__blame_authors(repo, r["commit"], p, f["hunks"]) if f["hunks"] else []


  @staticmethod
  def __interactive_rows(repo, revs, log, scope=None):
    """
    Builds per-revision interactive churn rows and counts blame failures.
    When `scope(commit, path, hunks) -> hunks` is provided, narrows scope.
    """
    tasks = []
    
    for r in revs:
      for p, f in r["files"].items():
        if scope is not None:
          if not (hunks := scope(r["commit"], p, f["hunks"])):
            continue

          scoped_del = sum(count for _, count in hunks)
          tasks.append((r, p, {"ins": f["ins"], "del": scoped_del, "hunks": hunks}))

        else:
          tasks.append((r, p, f))

    rows = []
    fails = 0

    if not tasks:
      return rows, fails

    with ThreadPoolExecutor(os.cpu_count() or 4) as ex:
      for i, (task, authors) in enumerate(zip(tasks, ex.map(lambda t: Churn.__blame_task(repo, t), tasks)), 1):
        r, p, f = task

        if authors is None:
          fails += 1
          authors = []

        others = [a for a in authors if a != r["author"]]
        rows.append({
            "commit": r["commit"], "author": r["author"], "file": p,
            "deleted": f["del"], "interactive": len(others),
            "pic": len(others) / f["del"] if f["del"] else 0.0,
            "naa": len(set(others)),
        })

        if i % 100 == 0 or i == len(tasks):
          print(f"\r  > Blame {i:,}/{len(tasks):,}", end="", file=sys.stderr, flush=True)

    print(file=sys.stderr)

    if fails:
      log(f"> Warning: Blame failed for {fails:,} (revision, file) pairs (non-interactive)")

    return rows, fails


  @staticmethod
  def __aggregate_files(revs_rows):
    """
    Aggregates per-revision interactive rows into per-file PIC-F and AvgNAA-F rows.
    """
    agg = defaultdict(lambda: {"revisions": 0, "deleted_lines": 0, "interactive_lines": 0, "naa_sum": 0})

    for row in revs_rows:
      a = agg[row["file"]]
      a["revisions"] += 1
      a["deleted_lines"] += row["deleted"]
      a["interactive_lines"] += row["interactive"]
      a["naa_sum"] += row["naa"]

    return [
      {
        "file": p, "revisions": a["revisions"], "deleted_lines": a["deleted_lines"],
        "interactive_lines": a["interactive_lines"],
        "pic_f": a["interactive_lines"] / a["deleted_lines"] if a["deleted_lines"] else 0.0,
        "avg_naa_f": a["naa_sum"] / a["revisions"]
      } for p, a in sorted(agg.items())
    ]


  @staticmethod
  def __sloc_by_file(repo, ref, exts):
    """
    Returns line counts per file at the given `ref`.
    """
    if not shutil.which("cloc"):
      raise SystemExit("error: cloc not found (sudo apt install cloc), or pass --no-sloc")

    with tempfile.TemporaryDirectory() as tmp:
      arch = subprocess.Popen(["git", "-C", str(repo), "archive", ref], stdout=subprocess.PIPE)
      subprocess.run(["tar", "-x", "-C", tmp], stdin=arch.stdout, check=True)
      arch.wait()

      cmd = ["cloc", "--by-file", "--csv", "--quiet", "--skip-uniqueness", tmp]

      if exts:
        cmd.insert(1, "--include-ext=" + ",".join(e.lstrip(".") for e in exts))

      lines = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout.splitlines()
      start = next((i for i, l in enumerate(lines) if l.startswith("language,")), None)
      sloc = {}

      if start is None:
        return sloc

      for row in csv.DictReader(lines[start:]):
        if row["filename"].startswith(tmp):
          sloc[os.path.relpath(row["filename"], tmp)] = int(row["code"])

      return sloc


  @staticmethod
  def resolve_repo(data_dir, repo):
    """
    Resolves a repo name under `data_dir`, or explicit path, to a git repo.
    """
    for p in (Path(data_dir) / repo, Path(repo)):
      if (p / ".git").exists() or (p / "HEAD").exists():
        return p.resolve()

    raise SystemExit(f"error: no git repo at {Path(data_dir) / repo} or {repo}")


  @staticmethod
  def revisions(repo, branch, since, until, exts, max_commits):
    """
    Yields a dict per non-merge revision with per-file insertions, deletions and deleted hunks.
    """
    exts = tuple(e if e.startswith(".") else "." + e for e in exts) if exts else None

    cmd = [
      "git", "-C", str(repo), "-c", "core.quotepath=off", "log", branch,
      "--no-merges", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
      "--use-mailmap", "-p", "-U0", "--src-prefix=a/", "--dst-prefix=b/",
      "--format=" + Churn.COMMIT_RE + "%H" + Churn.FIELD_SEP + "%aE"
    ]

    if since: cmd.append(f"--since={since}")
    if until: cmd.append(f"--until={until}")
    if max_commits: cmd.append(f"-n{max_commits}")

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    cur, path, old_path = None, None, None
    old_left = new_left = 0

    if proc.stdout:
      for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").rstrip("\n")

        if old_left or new_left:
          if (c := line[:1]) == "-": 
            old_left -= 1
          elif c == "+":
            new_left -= 1
          continue

        if line.startswith(Churn.COMMIT_RE):
          if cur: yield cur
          sha, email = line[1:].split(Churn.FIELD_SEP)
          cur = {"commit": sha, "author": Churn.__canon(email), "files": {}}
          path = None

        elif line.startswith("diff --git"):
          path = old_path = None

        elif line.startswith("--- "):
          old_path = line[4:].split("\t")[0]

        elif line.startswith("+++ "):
          new_path = line[4:].split("\t")[0]
          chosen = old_path if new_path == "/dev/null" else new_path
          chosen = chosen[2:] if chosen and chosen[:2] in ("a/", "b/") else chosen
          path = chosen if chosen and (exts is None or chosen.endswith(exts)) else None
          
        elif (m := Churn.HUNK_RE.match(line)):
          old_left = 1 if m[2] is None else int(m[2])
          new_left = 1 if m[4] is None else int(m[4])

          if path and cur is not None:
            file = cur["files"].setdefault(path, {"ins": 0, "del": 0, "hunks": []})
            file["ins"] += new_left
            file["del"] += old_left

            if old_left:
              file["hunks"].append((int(m[1]), old_left))

      if cur: yield cur
      proc.wait()

      if proc.returncode and proc.stderr:
        raise SystemExit("git log failed: " + proc.stderr.read().decode("utf-8", "replace"))


  @staticmethod
  def analyze(repo, ichurn=False, branch="HEAD", since=None, until=None, exts=None, max_commits=None, sloc=True, scope=None, log=None):
    """
    Returns metadata, file interactive/churn, and revision rows for a repo.
    """
    log = log or Churn.__log
    rep = Path(repo)

    file_churn = []
    slocs = {}
    fails = 0

    log("> Reading Git log...")
    revs = [r for r in Churn.revisions(rep, branch, since, until, exts, max_commits) if r["files"]]
    log(f"  > {len(revs):,} revisions touch matching files")

    stats = defaultdict(lambda: {"revisions": 0, "insertions": 0, "deletions": 0})

    for r in revs:
      for p, f in r["files"].items():
        s = stats[p]
        s["revisions"] += 1
        s["insertions"] += f["ins"]
        s["deletions"] += f["del"]

    commit = Churn.__git(rep, "rev-list", "-1", *[f"--until={until}"] if until else [], branch).strip()
    
    if sloc and revs:
      log(f"> Counting SLOC at {commit[:10]}...")
      slocs = Churn.__sloc_by_file(rep, commit, exts)

    for p in sorted(stats):
      stat = stats[p]
      churn = stat["insertions"] + stat["deletions"]
      loc = slocs.get(p)
      file_churn.append({"file": p, **stat, "churn": churn, "sloc": loc, "relative_churn": churn / loc if loc else None})

    res: dict[str, Any] = {"file_churn": file_churn, "file_ichurn": [], "revs_ichurn": []}
    
    if ichurn:
      if not (rep / ".git" / "objects" / "info" / "commit-graph").exists():
        log("> Building Git commit-graph index...")
        Churn.__git(rep, "commit-graph", "write", "--reachable", "--changed-paths")

      revs_rows, fails = Churn.__interactive_rows(rep, revs, log, scope=scope)
      res["revs_ichurn"] = revs_rows
      res["file_ichurn"] = Churn.__aggregate_files(revs_rows)

    res["meta"] = { # type: ignore - annoying...
        "repo": rep.name, "path": str(rep), "branch": branch, "end_commit": commit,
        "since": since, "until": until, "extensions": exts, "max_commits": max_commits,
        "revisions": len(revs), "files": len(file_churn),
        "insertions": sum(s["insertions"] for s in stats.values()),
        "deletions": sum(s["deletions"] for s in stats.values()),
        "blame_fails": fails, "timestamp": datetime.now().isoformat(timespec="seconds")
    }

    return res
