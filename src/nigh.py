from collections import defaultdict
from datetime import datetime
from pathlib import Path

import sys
import shutil
import posixpath
import subprocess
import tempfile
import csv
import heapq
import math
import re


class Proximity:
  """
  Function-level target proximity:
    graph = {
      "method": name, "tie": "line" (optional: equal weights order by line distance within a file),
      "nodes": {id: {"file", "name", "start", "end", "container"}},
      "edges": {id: {neighbor: {"weight", "kind"}}}
    }
  """
  HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
  BLOB_RE = re.compile(r"^index ([0-9a-f]{40,64})\.\.([0-9a-f]{40,64})")
  INCL_RE = re.compile(rb'^[ \t]*#[ \t]*include[ \t]*[<"]([^>"\n]+)[>"]', re.M)

  COMMIT_RE = "\x1e"
  FIELD_SEP = "\x1f"

  FUNC_KINDS = {"function", "method", "func"}
  CACHE_MAX = 50_000
  TREES_MAX = 8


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
  def __ctags():
    """
    Locates a universal-ctags binary (needed for function end lines).
    """
    for name in ("universal-ctags", "ctags-universal", "ctags"):
      if (path := shutil.which(name)) and "Universal Ctags" in subprocess.run([path, "--version"], capture_output=True, text=True).stdout:
        return path

    raise SystemExit("error: universal-ctags not found (sudo apt install universal-ctags)")


  @staticmethod
  def __ident(st, path, name):
    """
    Returns the function id `path::name`, using the file's original path when renames are tracked.
    """
    return sys.intern(f"{st['alias'].get(path, path)}::{name}")


  @staticmethod
  def __touches(start, end, hunks):
    """
    Tells whether any old-side hunk deletes lines of, or inserts lines inside, lines `start..end`.
    """
    return any((start <= s + c - 1 and s <= end) if c else (start <= s < end) for s, c in hunks)


  @staticmethod
  def __path_distance(a, b):
    """
    Counts the path components that differ between two files.
    """
    a, b = a.split("/"), b.split("/")
    same = next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))
    return len(a) + len(b) - 2 * same


  @staticmethod
  def __blob(st, sha):
    """
    Reads a blob through the persistent `git cat-file --batch` process.
    """
    cat = st["cat"]
    cat.stdin.write(sha.encode() + b"\n")
    cat.stdin.flush()
    head = cat.stdout.readline().split()

    return cat.stdout.read(int(head[2]) + 1)[:-1] if len(head) == 3 else b""


  @staticmethod
  def __includes(st, sha):
    """
    Returns the (include strings, include basenames) of a blob, cached by hash.
    """
    cache = st["incs"]

    if sha not in cache:
      if len(cache) >= Proximity.CACHE_MAX:
        del cache[next(iter(cache))]

      found = tuple(sys.intern(m.decode("utf-8", "replace")) for m in Proximity.INCL_RE.findall(Proximity.__blob(st, sha)))
      cache[sha] = (found, frozenset(i.rpartition("/")[2] for i in found))

    return cache[sha]


  @staticmethod
  def __functions(st, blobs):
    """
    Returns {path: [(name, start, end)]} for a {path: blob} map, parsing uncached blobs in one ctags run.
    """
    cache = st["funcs"]

    while len(cache) > Proximity.CACHE_MAX:
      del cache[next(iter(cache))]

    todo = {sha: posixpath.splitext(path)[1] for path, sha in blobs.items() if sha not in cache}

    if todo:
      with tempfile.TemporaryDirectory() as tmp:
        for sha, ext in todo.items():
          Path(tmp, sha + ext).write_bytes(Proximity.__blob(st, sha))
          cache[sha] = []

        cmd = [st["ctags"], "-f", "-", "--sort=no", "--excmd=number", "--fields=Kne", "-L", "-"]
        feed = "\n".join(sha + ext for sha, ext in todo.items()).encode()
        out = subprocess.run(cmd, cwd=tmp, input=feed, capture_output=True).stdout.decode("utf-8", "replace")

      for line in out.split("\n"):
        parts = line.split("\t")
        info = dict(p.split(":", 1) for p in parts[3:] if ":" in p)
        sha = parts[1].partition(".")[0] if len(parts) > 3 else None

        if sha in todo and "line" in info and Proximity.FUNC_KINDS & {info.get("kind"), *parts[3:]}:
          cache[sha].append((sys.intern(parts[0]), int(info["line"]), int(info.get("end", 0))))

      for sha in todo:
        rows = sorted(cache[sha], key=lambda r: r[1])
        cache[sha] = [
          (n, s, e if e >= s else max(s, rows[i + 1][1] - 1) if i + 1 < len(rows) else 1 << 30)
          for i, (n, s, e) in enumerate(rows)
        ]

    return {path: cache[sha] for path, sha in blobs.items()}


  @staticmethod
  def __place(st, snap, path, sha):
    """
    Sets, or removes with `sha=None`, a path in a snapshot and keeps its indexes in sync.
    """
    if st["exts"] and not path.endswith(st["exts"]):
      return

    base = path.rpartition("/")[2]
    old = snap["blobs"].pop(path, None)

    if old and st["inc"]:
      for b in Proximity.__includes(st, old)[1]:
        snap["users"][b].discard(path)

    if not sha:
      snap["names"][base].discard(path)
      return

    snap["blobs"][path] = sha
    snap["names"][base].add(path)

    if st["inc"]:
      for b in Proximity.__includes(st, sha)[1]:
        snap["users"][b].add(path)


  @staticmethod
  def __snapshot(st, repo, ref):
    """
    Loads the tree at `ref` as {path: blob} plus basename ("names") and includer ("users") indexes.
    """
    snap = {"blobs": {}, "names": defaultdict(set), "users": defaultdict(set)}

    try: out = Proximity.__git(repo, "ls-tree", "-r", ref) if ref else ""
    except subprocess.CalledProcessError: out = ""

    for line in out.split("\n"):
      meta, _, path = line.partition("\t")

      if path and meta.split()[1] == "blob":
        Proximity.__place(st, snap, path, meta.split()[2])

    return snap


  @staticmethod
  def __resolve(snap, src, inc):
    """
    Resolves an include string of `src` to a snapshot path (sibling, repo root, unique suffix) or None.
    """
    blobs, plain = snap["blobs"], posixpath.normpath(inc)
    near = posixpath.normpath(posixpath.join(posixpath.dirname(src), inc))

    if near in blobs: return near
    if plain in blobs: return plain

    hits = [p for p in snap["names"].get(plain.rpartition("/")[2], ()) if p.endswith("/" + plain)]
    return hits[0] if len(hits) == 1 else None


  @staticmethod
  def __linked(st, snap, path):
    """
    Returns {file: kind} for the files `path` includes or is included by.
    """
    blobs, base, out = snap["blobs"], path.rpartition("/")[2], {}

    for inc in Proximity.__includes(st, blobs[path])[0]:
      if (q := Proximity.__resolve(snap, path, inc)) and q != path:
        out[q] = "includes"

    for q in snap["users"].get(base, ()):
      if q != path and q not in out:
        if any(Proximity.__resolve(snap, q, i) == path for i in Proximity.__includes(st, blobs[q])[0] if i.endswith(base)):
          out[q] = "included_by"

    return out


  @staticmethod
  def __box(graph, box, path):
    """
    Adds a zero-hop container node and returns its id.
    """
    graph["nodes"].setdefault(box, {"file": path, "name": "", "start": 0, "end": 0, "container": True})
    graph["edges"].setdefault(box, {})
    return box


  @staticmethod
  def __add_file(graph, ctx, path, funcs, enter=None, leave=None, weight=1.0):
    """
    Adds a file's functions as nodes that step into the `enter` container and out of the `leave` one.
    """
    nodes, edges = graph["nodes"], graph["edges"]

    for box in {enter, leave} - {None}:
      Proximity.__box(graph, box, path)

    for name, start, end in funcs:
      nid = Proximity.__ident(ctx["st"], path, name)

      if nid not in nodes:
        nodes[nid] = {"file": path, "name": name, "start": start, "end": end, "container": False}
        edges[nid] = {}

      if enter: edges[nid][enter] = {"weight": weight, "kind": "within"}
      if leave: edges[leave][nid] = {"weight": weight, "kind": "contains"}


  @staticmethod
  def __spatial(repo, ref, ctx):
    """
    Builds the spatial graph: functions bridge through their file (nearer), then their directory.
    """
    graph = {"method": "spatial", "tie": "line", "nodes": {}, "edges": {}}
    blobs, k = ctx["snap"]["blobs"], ctx["k"]

    funcs = Proximity.__functions(ctx["st"], {p: blobs[p] for p in ctx["seeds"]})
    dirs = {p.rpartition("/")[0] for p, fs in funcs.items() if k is None or len({f[0] for f in fs}) <= k}

    if dirs:
      rest = {p: s for p, s in blobs.items() if p not in funcs and p.rpartition("/")[0] in dirs}
      funcs.update(Proximity.__functions(ctx["st"], rest))

    for p, fs in funcs.items():
      box, d = "@file:" + p, p.rpartition("/")[0]
      Proximity.__add_file(graph, ctx, p, fs, box, box, 2.0)

      if d in dirs:
        top = Proximity.__box(graph, "@dir:" + d, d)
        graph["edges"][box][top] = {"weight": 1.0, "kind": "within"}
        graph["edges"][top][box] = {"weight": 1.0, "kind": "contains"}

    return graph


  @staticmethod
  def __include(repo, ref, ctx):
    """
    Builds the include graph: a file's functions bridge to those of files it includes or is included by.
    """
    graph = {"method": "include", "nodes": {}, "edges": {}}
    st, snap = ctx["st"], ctx["snap"]
    links, level, seen = {}, set(ctx["seeds"]), set(ctx["seeds"])

    for _ in range(ctx["hops"]):
      for p in level:
        links[p] = Proximity.__linked(st, snap, p)

      level = {q for p in level for q in links[p]} - seen
      seen |= level

    funcs = Proximity.__functions(st, {p: snap["blobs"][p] for p in seen})

    for p in seen:
      Proximity.__add_file(graph, ctx, p, funcs[p], "@from:" + p, "@file:" + p)

    for p, linked in links.items():
      for q, kind in linked.items():
        graph["edges"]["@from:" + p]["@file:" + q] = {"weight": 1.0 / (1 + Proximity.__path_distance(p, q)), "kind": kind}

    return graph


  @staticmethod
  def __cochange(repo, ref, ctx):
    """
    Builds the co-change graph: functions modified together in at least `ctx["cochange"]` prior commits.
    """
    graph = {"method": "cochange", "nodes": {}, "edges": {}}
    st, co, blobs = ctx["st"], ctx["co"], ctx["snap"]["blobs"]
    level = {nid for ids in ctx["seeds"].values() for nid in ids}
    seen, pairs = set(level), []

    for _ in range(ctx["hops"]):
      pairs += [(u, v, n) for u in level for v, n in co.get(u, {}).items() if n >= ctx["cochange"]]
      level = {v for _, v, _ in pairs} - seen
      seen |= level

    files = {st["where"].get(c, c) for c in {nid.partition("::")[0] for nid in seen}}
    funcs = Proximity.__functions(st, {p: blobs[p] for p in files if p in blobs})

    for p, fs in funcs.items():
      Proximity.__add_file(graph, ctx, p, fs)

    for u, v, n in pairs:
      if u in graph["nodes"] and v in graph["nodes"]:
        graph["edges"][u][v] = graph["edges"][v][u] = {"weight": float(n), "kind": "cochange"}

    return graph


  METHODS = {"spatial": __spatial, "include": __include, "cochange": __cochange}


  @staticmethod
  def neighborhood(graph, node, hops=1, k=None, mtime=None):
    """
    Returns [(node_id, hop, weight)] for `node` plus its nearest functions within `hops`, capped at `k`.
    """
    nodes, edges, mtime = graph["nodes"], graph["edges"], mtime or {}

    if node not in nodes:
      return []

    seen, level = {node: (0, math.inf)}, [node]

    for hop in range(1, hops + 1):
      found = {}

      for src in level:
        stack, via = [(src, math.inf)], {}

        while stack:
          cur, w = stack.pop()

          for nxt, e in edges.get(cur, {}).items():
            nw = min(w, e["weight"])

            if nodes[nxt]["container"]:
              if nw > via.get(nxt, 0):
                via[nxt] = nw
                stack.append((nxt, nw))

            elif nxt not in seen and nw > found.get(nxt, 0):
              found[nxt] = nw

      for nid, w in found.items():
        seen[nid] = (hop, w)

      level = list(found)

      if not level or (k is not None and len(seen) > k):
        break

    home, line = nodes[node], graph.get("tie") == "line"
    del seen[node]

    def rank(item):
      nid, (hop, w) = item
      n = nodes[nid]
      gap = abs(n["start"] - home["start"]) if line and n["file"] == home["file"] else 0
      return (hop, -w, gap, -mtime.get(nid, 0), nid)

    near = sorted(seen.items(), key=rank) if k is None else heapq.nsmallest(k, seen.items(), key=rank)
    return [(node, 0, math.inf)] + [(nid, hop, w) for nid, (hop, w) in near]


  @staticmethod
  def __score(nbhd, fixed, ts, half_life):
    """
    Scores one neighborhood against the fixes known before `ts` (half-life in days).
    """
    count, recency, near = 0, 0.0, None

    for nid, hop, _ in nbhd:
      prior = [t for t in fixed.get(nid, ()) if t < ts]

      if prior:
        count += 1
        recency += sum(0.5 ** ((ts - t) / (half_life * 86400)) for t in prior)
        near = hop if near is None else min(near, hop)

    return {"fixed_any": int(count > 0), "fix_count": count, "fix_recency": recency, "nbhd_size": len(nbhd), "min_hop": near}


  @staticmethod
  def __peak(scores):
    """
    Aggregates function scores by maximum, and `min_hop` by minimum.
    """
    scores = list(scores)
    hops = [s["min_hop"] for s in scores if s["min_hop"] is not None]
    cols = ("fixed_any", "fix_count", "fix_recency", "nbhd_size")

    return {**{c: max((s[c] for s in scores), default=0) for c in cols}, "min_hop": min(hops) if hops else None}


  @staticmethod
  def __revisions(repo, args, renames=False, feed=None):
    """
    Yields a dict per revision with committer time, first parent and per-file blobs and old-side hunks.
    """
    cmd = [
      "git", "-C", str(repo), "-c", "core.quotepath=off", "log", *args,
      "--no-color", "--no-ext-diff", "--no-textconv", "--use-mailmap", "--full-index", "-p", "-U0",
      "-M" if renames else "--no-renames", "--src-prefix=a/", "--dst-prefix=b/",
      "--format=" + Proximity.COMMIT_RE + Proximity.FIELD_SEP.join(("%H", "%aE", "%ct", "%P"))
    ]

    with tempfile.TemporaryFile() as tmp:
      tmp.write((feed or "").encode())
      tmp.seek(0)

      proc = subprocess.Popen(cmd, stdin=tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
      cur = file = None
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

          if line.startswith(Proximity.COMMIT_RE):
            if cur: yield cur
            sha, email, ts, parents = line[1:].split(Proximity.FIELD_SEP)
            cur = {
              "commit": sha, "author": email.strip().strip("<>").lower(), "ts": int(ts),
              "parent": parents.split(" ")[0] or None, "files": []
            }
            file = None

          elif cur is not None and line.startswith("diff --git a/"):
            path = line[13:13 + (len(line) - 16) // 2]
            file = {"old": path, "new": path, "a": None, "b": None, "hunks": []}
            cur["files"].append(file)

          elif file is None:
            continue

          elif line.startswith("rename from "):
            file["old"] = line[12:]

          elif line.startswith("rename to "):
            file["new"] = line[10:]

          elif (m := Proximity.BLOB_RE.match(line)):
            file["a"], file["b"] = m[1], m[2]

          elif (m := Proximity.HUNK_RE.match(line)):
            old_left = 1 if m[2] is None else int(m[2])
            new_left = 1 if m[4] is None else int(m[4])
            file["hunks"].append((int(m[1]), old_left))

        if cur: yield cur
        proc.wait()

        if proc.returncode and proc.stderr:
          raise SystemExit("git log failed: " + proc.stderr.read().decode("utf-8", "replace"))


  @staticmethod
  def __fix_events(repo, st, fixes):
    """
    Returns time-sorted (committer time, [(path, function)]) events for the functions each fix changed.
    """
    if not fixes or not Path(fixes).exists():
      raise SystemExit(f"error: fixes csv not found: {fixes} (pass --fixes with a `commit` column)")

    with open(fixes, newline="", encoding="utf-8-sig") as f:
      rows = list(csv.DictReader(f))

    if rows and "commit" not in rows[0]:
      raise SystemExit(f"error: {fixes} must contain a `commit` column")

    shas = sorted({(r["commit"] or "").strip() for r in rows} - {""})
    cmd = ["git", "-C", str(repo), "cat-file", "--batch-check"]
    out = subprocess.run(cmd, input="\n".join(shas) + "\n", capture_output=True, text=True, check=True).stdout
    good = [l.split()[0] for l in out.splitlines() if l.split()[1:2] == ["commit"]]
    events = []

    for rev in Proximity.__revisions(repo, ["--no-walk=unsorted", "--stdin"], False, "\n".join(good)) if good else ():
      old = {
        f["old"]: f for f in rev["files"]
        if f["hunks"] and f["a"] and f["a"].strip("0") and (not st["exts"] or f["old"].endswith(st["exts"]))
      }
      funcs = Proximity.__functions(st, {p: f["a"] for p, f in old.items()})
      hit = [(p, n) for p, fs in funcs.items() for n, s, e in fs if Proximity.__touches(s, e, old[p]["hunks"])]

      if hit:
        events.append((rev["ts"], hit))

    return sorted(events, key=lambda e: e[0])


  @staticmethod
  def __walk(repo, fixes, methods, hops, k, half_life, renames, cochange, bulk, branch, since, until, exts, max_commits, log):
    """
    Yields (revision, {old path: [(node, start, end)]}, {method: {node: score}}) per revision, oldest first.
    """
    for m in methods:
      if m not in Proximity.METHODS:
        raise SystemExit(f"error: unknown proximity method '{m}' (choices: {', '.join(Proximity.METHODS)})")

    st = {
      "ctags": Proximity.__ctags(), "funcs": {}, "incs": {}, "alias": {}, "where": {}, "inc": "include" in methods,
      "exts": tuple(e if e.startswith(".") else "." + e for e in exts) if exts else None,
      "cat": subprocess.Popen(["git", "-C", str(repo), "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    }
    fixed, mtime, co, trees, at = defaultdict(list), {}, defaultdict(dict), {}, 0
    args = [branch, "--no-merges", "--reverse", "--date-order"]

    if since: args.append(f"--since={since}")
    if until: args.append(f"--until={until}")
    if max_commits: args.append(f"-n{max_commits}")

    try:
      log("> Reading fixes...")
      events = Proximity.__fix_events(repo, st, fixes)
      log(f"  > {len(events):,} fixing commits touch functions")
      log("> Walking revisions...")

      for i, rev in enumerate(Proximity.__revisions(repo, args, renames), 1):
        while at < len(events) and events[at][0] < rev["ts"]:
          for path, name in events[at][1]:
            fixed[Proximity.__ident(st, path, name)].append(events[at][0])
          at += 1

        snap = trees.pop(rev["parent"], None) or Proximity.__snapshot(st, repo, rev["parent"])
        blobs = snap["blobs"]
        hunks = {f["old"]: f["hunks"] for f in rev["files"] if f["hunks"] and f["old"] in blobs}
        touched = {}

        for path, funcs in Proximity.__functions(st, {p: blobs[p] for p in hunks}).items():
          hit = [(Proximity.__ident(st, path, n), s, e) for n, s, e in funcs if Proximity.__touches(s, e, hunks[path])]
          if hit: touched[path] = hit

        ids = sorted({nid for hit in touched.values() for nid, _, _ in hit})
        ctx = {
          "st": st, "snap": snap, "hops": hops, "k": k, "co": co, "cochange": cochange,
          "seeds": {p: [nid for nid, _, _ in hit] for p, hit in touched.items()}
        }
        scores = {}

        for m in methods if ids else ():
          graph = Proximity.METHODS[m](repo, rev["parent"], ctx)
          scores[m] = {
            nid: Proximity.__score(Proximity.neighborhood(graph, nid, hops, k, mtime), fixed, rev["ts"], half_life)
            for nid in ids
          }

        yield rev, touched, scores

        for nid in ids:
          mtime[nid] = rev["ts"]

        if "cochange" in methods and len(ids) <= bulk:
          for j, u in enumerate(ids):
            for v in ids[j + 1:]:
              co[u][v] = co[v][u] = co[u].get(v, 0) + 1

        for f in rev["files"]:
          if f["old"] != f["new"]:
            sha = f["b"] or blobs.get(f["old"])
            Proximity.__place(st, snap, f["old"], None)
            Proximity.__place(st, snap, f["new"], sha)
            canon = st["alias"].pop(f["old"], f["old"])
            st["alias"][f["new"]], st["where"][canon] = canon, f["new"]

          elif f["b"]:
            Proximity.__place(st, snap, f["new"], f["b"] if f["b"].strip("0") else None)

        trees[rev["commit"]] = snap

        if len(trees) > Proximity.TREES_MAX:
          del trees[next(iter(trees))]

        if i % 100 == 0:
          print(f"\r  > Revision {i:,}", end="", file=sys.stderr, flush=True)

      print(file=sys.stderr)

    finally:
      st["cat"].kill()


  @staticmethod
  def analyze(
    repo, fixes=None, methods=None, hops=1, k=20, half_life=365.25, renames=False, cochange=2, bulk=30,
    branch="HEAD", since=None, until=None, exts=None, max_commits=None, log=None
  ):
    """
    Returns metadata, per-(file, method) and per-(revision, method) proximity rows for a repo.
    """
    log = log or Proximity.__log
    rep = Path(repo)
    methods = list(methods or Proximity.METHODS)
    revs_rows, agg, count = [], {}, 0
    walk = Proximity.__walk(rep, fixes, methods, hops, k, half_life, renames, cochange, bulk, branch, since, until, exts, max_commits, log)

    for rev, touched, scores in walk:
      count += 1

      for m in methods:
        per = scores.get(m, {})
        revs_rows.append({
          "commit": rev["commit"], "author": rev["author"], "committed": rev["ts"],
          "method": m, "functions": len(per), **Proximity.__peak(per.values())
        })

        for path, hit in touched.items():
          top = Proximity.__peak(per[nid] for nid, _, _ in hit)
          a = agg.setdefault((path, m), {"revisions": 0, "fixed_revs": 0, "fix_count": 0, "fix_recency": 0.0, "nbhd_sum": 0, "min_hop": None})
          a["revisions"] += 1
          a["fixed_revs"] += top["fixed_any"]
          a["fix_count"] = max(a["fix_count"], top["fix_count"])
          a["fix_recency"] = max(a["fix_recency"], top["fix_recency"])
          a["nbhd_sum"] += top["nbhd_size"]
          a["min_hop"] = min((h for h in (a["min_hop"], top["min_hop"]) if h is not None), default=None)

    file_rows = [
      {
        "file": p, "method": m, "revisions": a["revisions"], "fixed_revs": a["fixed_revs"],
        "fix_count": a["fix_count"], "fix_recency": a["fix_recency"],
        "nbhd_size": a["nbhd_sum"] / a["revisions"], "min_hop": a["min_hop"]
      } for (p, m), a in sorted(agg.items())
    ]
    commit = Proximity.__git(rep, "rev-list", "-1", *[f"--until={until}"] if until else [], branch).strip()

    return {
      "file_proximity": file_rows, "revs_proximity": revs_rows,
      "meta": {
        "repo": rep.name, "path": str(rep), "branch": branch, "end_commit": commit,
        "since": since, "until": until, "extensions": exts, "max_commits": max_commits,
        "methods": methods, "hops": hops, "k": k, "half_life": half_life, "fixes": str(fixes),
        "renames": renames, "cochange": cochange, "bulk": bulk, "revisions": count,
        "files": len({p for p, _ in agg}), "timestamp": datetime.now().isoformat(timespec="seconds")
      }
    }


  @staticmethod
  def scope(
    repo, fixes, methods=None, hops=1, k=20, renames=False, cochange=2, bulk=30,
    branch="HEAD", since=None, until=None, exts=None, max_commits=None, log=None
  ):
    """
    Returns a `scope(commit, path, hunks) -> hunks` callable for `Churn.analyze` that keeps only
    the deleted hunks inside functions within `hops` of a fix known before that commit.
    """
    log = log or Proximity.__log
    methods = list(methods or Proximity.METHODS)
    hot = {}
    walk = Proximity.__walk(Path(repo), fixes, methods, hops, k, 365.25, renames, cochange, bulk, branch, since, until, exts, max_commits, log)

    for rev, touched, scores in walk:
      for path, hit in touched.items():
        spans = [(s, e) for nid, s, e in hit if any(per[nid]["fixed_any"] for per in scores.values())]
        if spans: hot[(rev["commit"], path)] = spans

    return lambda commit, path, hunks: [
      (s, c) for s, c in hunks if any(a <= s + c - 1 and s <= b for a, b in hot.get((commit, path), ()))
    ]
