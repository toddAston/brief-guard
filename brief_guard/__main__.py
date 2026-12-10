"""CLI entry point for brief-guard (`python -m brief_guard` or `brief-guard`)."""

from __future__ import annotations

import argparse
from datetime import date
import json
from pathlib import Path
import sys
from typing import Sequence

from brief_guard.diffcheck import (
    BoundsReport,
    BoundsSpec,
    DiffFactsError,
    build_bounds_report,
    diff_facts,
)
from brief_guard.enforce import check_diff_against_brief
from brief_guard.load import LoadedBrief, load_brief, parse_brief
from brief_guard.model import BriefError, normalize_brief_path
from brief_guard.vocabulary import BRIEF_DIR, BRIEF_PATH

EXIT_OK = 0
EXIT_VIOLATION = 1
EXIT_USAGE = 2
EXIT_INTERNAL = 3
EXIT_HELD = 4


def _parse_day(raw: str | None) -> date:
    if raw is None:
        return date.today()
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid YYYY-MM-DD date: {raw!r}") from exc


def _render_brief_summary(loaded: LoadedBrief) -> str:
    lines = [
        f"brief: {loaded.source.path} @ {loaded.source.commit[:12]} ({loaded.source.author_email or 'unknown'})",
        f"purpose: [{loaded.document.purpose.kind}] {loaded.document.purpose.statement}",
        f"active objectives ({len(loaded.active)}): {', '.join(loaded.active)}",
    ]
    if loaded.frozen:
        lines.append(f"frozen objectives: {', '.join(loaded.frozen)}")
    if loaded.ended:
        lines.append(f"ended objectives: {', '.join(loaded.ended)}")
    if loaded.report_first:
        lines.append(f"report-first objectives: {', '.join(loaded.report_first)}")
    b = loaded.bounds
    lines.append(f"protected: {', '.join((*b.protected, *b.read_only))}")
    if b.ask_first_paths:
        lines.append(f"ask-first paths: {', '.join(b.ask_first_paths)}")
    lines.append(
        "allowed paths: "
        + ("anywhere not protected" if b.allowed_paths is None else (", ".join(b.allowed_paths) or "(none)"))
    )
    if b.max_changed_lines is not None:
        lines.append(f"max changed lines: {b.max_changed_lines}")
    for gap in loaded.gaps:
        lines.append(f"gap [{gap.objective_id}]: {gap.detail}")
    for notice in loaded.notices:
        lines.append(f"notice: {notice}")
    return "\n".join(lines)


def _render_diff_report(report: BoundsReport) -> str:
    target = report.head_commit[:12] if report.head_commit else "working-tree"
    lines = [
        f"status: {report.status()} ({report.base_commit[:12]}..{target})",
        f"checked: {', '.join(report.checked_kinds)}",
    ]
    for hit in report.hits:
        tag = "BLOCK" if hit.strictness == "prohibit" else "HOLD"
        lines.append(f"  [{tag}] {hit.kind}: {hit.detail}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brief-guard",
        description="Deterministic .agent/brief.toml contract and Git-diff policy gate.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_check = sub.add_parser("check", help="validate a committed .agent/brief.toml (or --file)")
    p_check.add_argument("--repo", default=".", help="Git repository path (default: .)")
    p_check.add_argument("--commit", default="HEAD", help="commit from which to read the brief")
    p_check.add_argument("--path", default=BRIEF_PATH, help=f"brief path in repo (default: {BRIEF_PATH})")
    p_check.add_argument("--file", help="validate a standalone TOML file on disk without Git")
    p_check.add_argument("--owner", action="append", default=[], help="authorized brief author email (repeatable)")
    p_check.add_argument("--objective", action="append", default=[], help="narrow bounds to specific objective id(s)")
    p_check.add_argument("--date", type=_parse_day, default=None, help="evaluation date YYYY-MM-DD")
    p_check.add_argument("--json", action="store_true", help="emit JSON output")

    p_diff = sub.add_parser("diff", help="check a Git diff or working tree against brief or CLI bounds")
    p_diff.add_argument("--repo", default=".", help="Git repository path (default: .)")
    p_diff.add_argument("--base", default="HEAD", help="base commit (default: HEAD)")
    p_diff.add_argument("--head", default=None, help="candidate commit (omit to check working tree)")
    p_diff.add_argument("--path", default=BRIEF_PATH, help=f"brief path at base commit (default: {BRIEF_PATH})")
    p_diff.add_argument("--no-brief", action="store_true", help="evaluate using CLI-supplied flags without a committed brief")
    p_diff.add_argument("--protect", action="append", default=[], help="extra protected path prefix (repeatable)")
    p_diff.add_argument("--allow-path", action="append", default=[], help="allowed path prefix when --no-brief is used")
    p_diff.add_argument("--max-lines", type=int, default=None, help="maximum changed lines cap")
    p_diff.add_argument("--owner", action="append", default=[], help="authorized brief author email (repeatable)")
    p_diff.add_argument("--objective", action="append", default=[], help="specific objective id(s) to enforce")
    p_diff.add_argument("--date", type=_parse_day, default=None, help="evaluation date YYYY-MM-DD")
    p_diff.add_argument(
        "--hold-exit-code",
        type=int,
        default=EXIT_VIOLATION,
        help="exit code when only ask_first holds are triggered (default: 1; pass 4 to distinguish holds in CI)",
    )
    p_diff.add_argument("--json", action="store_true", help="emit JSON report")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.subcommand == "check":
            if args.file:
                doc = parse_brief(Path(args.file).read_text(encoding="utf-8"))
                payload = {
                    "file": str(args.file),
                    "valid": True,
                    "purpose_kind": doc.purpose.kind,
                    "objectives": [o.id for o in doc.objectives],
                }
                if args.json:
                    print(json.dumps(payload, indent=2))
                else:
                    print(f"valid brief file: {args.file} ({len(doc.objectives)} objective(s))")
                return EXIT_OK

            loaded = load_brief(
                args.repo,
                commit=args.commit,
                path=args.path,
                owners=args.owner,
                today=args.date,
                objective_ids=args.objective or None,
            )
            if args.json:
                print(json.dumps(loaded.report(), indent=2))
            else:
                print(_render_brief_summary(loaded))
            return EXIT_OK

        # diff subcommand
        if args.no_brief:
            protected = [BRIEF_DIR, *(normalize_brief_path(p) for p in args.protect)]
            allowed = [normalize_brief_path(p) for p in args.allow_path]
            spec = BoundsSpec(
                protected=tuple(dict.fromkeys(protected)),
                allowed_paths=tuple(dict.fromkeys(allowed)),
                max_changed_lines=args.max_lines,
            )
            facts = diff_facts(args.repo, base_commit=args.base, head_commit=args.head)
            report = build_bounds_report(facts, spec)
        else:
            _, report = check_diff_against_brief(
                args.repo,
                base_commit=args.base,
                head_commit=args.head,
                brief_path=args.path,
                owners=args.owner,
                today=args.date,
                objective_ids=args.objective or None,
            )

        if args.json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            print(_render_diff_report(report))

        if report.blocking():
            return EXIT_VIOLATION
        if report.held():
            return args.hold_exit_code
        return EXIT_OK

    except (BriefError, DiffFactsError, ValueError) as exc:
        if getattr(args, "json", False):
            problems = list(exc.problems) if isinstance(exc, BriefError) else [str(exc)]
            print(json.dumps({"error": str(exc), "problems": problems, "exit_code": EXIT_USAGE}, indent=2))
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # pragma: no cover - defensive CLI barrier
        print(f"internal error: {exc}", file=sys.stderr)
        return EXIT_INTERNAL


if __name__ == "__main__":
    raise SystemExit(main())
