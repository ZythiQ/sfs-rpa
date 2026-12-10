from src.churn import Churn
from src.nigh import Proximity

from tabulate import tabulate
from pathlib import Path

import argparse
import csv
import json


class Peek:
  """
  Peek CLI: python src/main.py {churn, ichurn, prox} <repo> [options].
  """
  DATA_DIR = Path(__file__).resolve().parent.parent / "data"
  COLUMNS = {
    "file": ("file", "str"),
    "revisions": ("revs", "int"),
    "insertions": ("ins", "int"),
    "deletions": ("del", "int"),
    "churn": ("churn", "int"),
    "sloc": ("sloc", "opt_int"),
    "relative_churn": ("rel churn", "pct"),
    "pic_f": ("PIC-F", "pct"),
    "avg_naa_f": ("AvgNAA-F", "float"),
    "method": ("method", "str"),
    "fixed_revs": ("fixed revs", "int"),
    "fix_count": ("fixes", "int"),
    "fix_recency": ("recency", "float"),
    "nbhd_size": ("nbhd", "float"),
    "min_hop": ("min hop", "opt_int")
  }
  VIEWS = {
    "churn": ["file", "revisions", "insertions", "deletions", "churn", "sloc", "relative_churn"],
    "ichurn": ["file", "revisions", "churn", "relative_churn", "pic_f", "avg_naa_f"],
    "prox": ["file", "method", "revisions", "fixed_revs", "fix_count", "fix_recency", "nbhd_size", "min_hop"]
  }
  SORTS = {"churn": "churn", "ichurn": "pic_f", "prox": "fix_recency"}
  COMMANDS = {
    "churn": "standard code churn",
    "ichurn": "interactive churn (PIC, NAA) + standard churn",
    "prox": "function-level proximity to known fixes"
  }
  TEXT = ("file", "method")
  SAVES = ("file_churn", "file_ichurn", "revs_ichurn", "file_proximity", "revs_proximity")


  @staticmethod
  def __build_parser():
    """
    Builds the argparse parser with the churn, ichurn and prox subcommands.
    """
    parser = argparse.ArgumentParser(prog="peek", description="Code churn, interactive churn and bug proximity processor.")
    sub = parser.add_subparsers(dest="command", required=True)
    methods = list(Proximity.METHODS)

    for cmd, helptext in Peek.COMMANDS.items():
      s = sub.add_parser(cmd, help=helptext, description=helptext)
      s.add_argument("repo", help="directory name under data/, or a path to a git repo")
      s.add_argument("--since", help="only revisions after this date (e.g. 2004-01-01)")
      s.add_argument("--until", help="only revisions before this date")
      s.add_argument("--branch", default="HEAD", help="ref to walk (default: HEAD)")
      s.add_argument("--extensions", nargs="+", metavar="EXT", help="e.g. --extensions .c .h (default: all files)")
      s.add_argument("--max-commits", type=int, default=None, help="most recent N revisions (default: unlimited)")
      s.add_argument("--top", type=int, default=20, help="rows in terminal table (default: 20)")
      s.add_argument("--sort", default=Peek.SORTS[cmd], choices=[c for c in Peek.VIEWS[cmd] if c not in Peek.TEXT], help=f"terminal sort column (default: {Peek.SORTS[cmd]})")
      s.add_argument("--out", type=Path, help="output dir (default: data/results/<repo>/)")
      s.add_argument("--no-save", action="store_true", help="terminal output only")
      s.add_argument("--format", choices=["csv", "json", "both"], default="csv", help="saved format (default: csv)")

      if cmd != "prox":
        s.add_argument("--no-sloc", action="store_true", help="skip cloc / SLOC (faster)")

      if cmd != "churn":
        s.add_argument("--fixes", type=Path, required=cmd == "prox", help="csv of fixing commits with a `commit` column")
        s.add_argument("--hops", type=int, default=1, help="neighborhood radius in hops (default: 1)")
        s.add_argument("--k", type=int, default=20, help="neighbors kept per function, 0 = uncapped (default: 20)")
        s.add_argument("--renames", action="store_true", help="follow file renames (default: off)")

      if cmd == "ichurn":
        s.add_argument("--scope-methods", nargs="+", choices=methods, metavar="METHOD", help=f"only blame hunks near known fixes under these methods ({', '.join(methods)}); needs --fixes")

      if cmd == "prox":
        s.add_argument("--methods", nargs="+", choices=methods, default=methods, metavar="METHOD", help=f"proximity methods (default: {' '.join(methods)})")
        s.add_argument("--half-life", type=float, default=365.25, help="fix recency half-life in days (default: 365.25)")

    return parser


  @staticmethod
  def __fmt(kind, value):
    """
    Formats a table cell according to its column kind.
    """
    if kind == "int":
      return f"{value:,}"

    if kind == "opt_int":
      return "-" if value is None else f"{value:,}"

    if kind == "pct":
      return "-" if value is None else f"{value * 100:.1f}%"

    if kind == "float":
      return f"{value:.2f}"

    return str(value)


  @staticmethod
  def __render(rows, cols):
    """
    Renders rows as a plain text table with the given column keys.
    """
    headers = [Peek.COLUMNS[c][0] for c in cols]
    body = [[Peek.__fmt(Peek.COLUMNS[c][1], r[c]) for c in cols] for r in rows]
    align = ["left" if c in Peek.TEXT else "right" for c in cols]

    return tabulate(body, headers, tablefmt="simple", colalign=align, disable_numparse=True)


  @staticmethod
  def __save_rows(out_dir, name, rows, fmt):
    """
    Saves rows to `out_dir` as csv and/or json, skipping empty row sets.
    """
    if rows:
      if fmt in ("csv", "both"):
        with open(out_dir / f"{name}.csv", "w", newline="") as f:
          writer = csv.DictWriter(f, fieldnames=list(rows[0]))
          writer.writeheader()
          writer.writerows(rows)

      if fmt in ("json", "both"):
        with open(out_dir / f"{name}.json", "w") as f:
          json.dump(rows, f, indent=1)


  @staticmethod
  def main():
    """
    Parses arguments, runs the analysis, prints the top files and saves the results.
    """
    args = Peek.__build_parser().parse_args()

    ichurn, prox = args.command == "ichurn", args.command == "prox"
    scoped = ichurn and bool(args.scope_methods)

    if scoped and not args.fixes:
      raise SystemExit("error: --scope-methods needs --fixes")

    repo = Churn.resolve_repo(Peek.DATA_DIR, args.repo)
    common = {
      "branch": args.branch, "since": args.since, "until": args.until,
      "exts": args.extensions, "max_commits": args.max_commits
    }

    if prox:
      res = Proximity.analyze(
        repo, fixes=args.fixes, methods=args.methods, hops=args.hops, k=args.k or None, # type: ignore
        half_life=args.half_life, renames=args.renames, **common
      )
      rows = res["file_proximity"]

    else:
      scope = Proximity.scope(
        repo, args.fixes, methods=args.scope_methods, hops=args.hops, k=args.k or None, # type: ignore
        renames=args.renames, **common
      ) if scoped else None

      res = Churn.analyze(repo, ichurn=ichurn, sloc=not args.no_sloc, scope=scope, **common)
      rows = res["file_churn"]

    meta = res["meta"]

    if ichurn:
      ic = {r["file"]: r for r in res["file_ichurn"]}
      rows = [{**r, **ic[r["file"]]} for r in rows if r["file"] in ic]
      meta["interactive_lines"] = sum(r["interactive_lines"] for r in res["file_ichurn"])

    rows.sort(key=lambda r: (r[args.sort] is not None, r[args.sort] or 0), reverse=True)

    span = f"{args.since or 'start'}..{args.until or args.branch}"
    exts = " ".join(args.extensions) if args.extensions else "all files"

    print(f"\n> Peek: {meta['repo']} | {args.command} | {span} | {exts}")

    if prox:
      print(f"> Revisions: {meta['revisions']:,}   files: {meta['files']:,}   methods: {' '.join(meta['methods'])}   hops: {meta['hops']}   k: {meta['k'] or 'all'}")
    else:
      print(f"> Revisions: {meta['revisions']:,}   files: {meta['files']:,}   insertions: {meta['insertions']:,}   deletions: {meta['deletions']:,}")

    if ichurn: print(f"interactive lines: {meta['interactive_lines']:,}")
    if scoped: print(f"> Scope: {' '.join(args.scope_methods)} | hops {args.hops} | k {args.k or 'all'} | {len(rows):,} files in scope")

    print(f"\nTop {min(args.top, len(rows))} {'file/method rows' if prox else 'files'} by {Peek.COLUMNS[args.sort][0].title()}:")
    print(Peek.__render(rows[:args.top], Peek.VIEWS[args.command]) if rows else "(no rows)")

    if not args.no_save:
      out = args.out or Peek.DATA_DIR / "results" / meta["repo"]
      out.mkdir(parents=True, exist_ok=True)

      for name in Peek.SAVES:
        Peek.__save_rows(out, name, res.get(name), args.format)

      with open(out / "summary.json", "w") as f:
        json.dump({"command": args.command, "args": vars(args), **meta}, f, indent=1, default=str)

      print(f"\n> Saved -> {out}")


if __name__ == "__main__":
  Peek.main()
