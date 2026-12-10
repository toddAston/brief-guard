"""Offline unit and Git-integration tests for brief-guard."""

from __future__ import annotations

from datetime import date
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from brief_guard import (
    BoundsDivergence,
    BoundsSpec,
    BriefError,
    __main__ as cli,
    build_bounds_report,
    check_contract_command,
    check_diff_against_brief,
    diff_facts,
    load_brief,
    parse_brief,
    verify_committed,
)


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=input_bytes,
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode("utf-8", "replace").strip()


SAMPLE_BRIEF = """
version = 1

[purpose]
kind = "commercial"
statement = "Preserve auth, test rigor, and dependency stability."

[standing]
protected = ["src/auth/"]
read_only = ["docs/contracts/"]
ask_first_paths = ["migrations/"]
prohibit = ["outside_allowed_paths", "weaken_checks"]
ask_first = ["new_dependency", "size_cap"]

[[objective]]
id = "cache-fix"
type = "correctness"
statement = "Repair cache invalidation."
allowed_paths = ["src/cache/", "tests/", "pyproject.toml", "package.json", "Cargo.toml"]
max_changed_lines = 25

[[objective.success]]
metric = "Tests pass"
how = "measured"
command = ["python", "-m", "unittest"]
"""


class BriefGuardTests(unittest.TestCase):
    def _init_repo(self, brief_toml: str = SAMPLE_BRIEF) -> tuple[tempfile.TemporaryDirectory[str], Path]:
        tmp = tempfile.TemporaryDirectory(prefix="test-brief-guard-")
        root = Path(tmp.name)
        _git(root, "init", "-q")
        _git(root, "config", "user.name", "Maintainer")
        _git(root, "config", "user.email", "owner@example.com")

        (root / ".agent").mkdir()
        (root / ".agent/brief.toml").write_text(brief_toml.strip() + "\n", encoding="utf-8")
        (root / "src/auth").mkdir(parents=True)
        (root / "src/auth/tokens.py").write_text("def verify():\n    return True\n", encoding="utf-8")
        (root / "src/cache").mkdir(parents=True)
        (root / "src/cache/store.py").write_text("def invalidate(key):\n    return key\n", encoding="utf-8")
        (root / "docs/contracts").mkdir(parents=True)
        (root / "docs/contracts/api.md").write_text("# Public API v1\n", encoding="utf-8")
        (root / "migrations").mkdir()
        (root / "migrations/001.sql").write_text("SELECT 1;\n", encoding="utf-8")
        (root / "tests").mkdir()
        (root / "tests/test_cache.py").write_text(
            "def test_invalidate():\n    assert True  # noqa: F401\n", encoding="utf-8"
        )
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27"]\n\n'
            "[tool.coverage.report]\nfail_under = 85\n",
            encoding="utf-8",
        )
        (root / "package.json").write_text(
            json.dumps({"name": "demo", "dependencies": {"zod": "^3.22.0"}, "scripts": {"test": "vitest"}}),
            encoding="utf-8",
        )
        (root / "Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\n',
            encoding="utf-8",
        )
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "initial commit")
        return tmp, root

    def test_unknown_keys_and_schema_errors_fail_closed_together(self) -> None:
        bad_toml = """
        version = true
        extra_fence = "ignored?"
        [purpose]
        kind = "unknown_kind"
        statement = ""
        """
        with self.assertRaises(BriefError) as ctx:
            parse_brief(bad_toml)
        msg = str(ctx.exception)
        self.assertIn("extra_fence: unknown key", msg)
        self.assertIn("version: must be the integer 1", msg)
        self.assertIn("purpose.kind", msg)

    def test_uncommitted_brief_is_refused_and_owner_email_is_enforced(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="test-uncommitted-brief-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _git(root, "init", "-q")
        _git(root, "config", "user.name", "Maintainer")
        _git(root, "config", "user.email", "owner@example.com")
        (root / "README.md").write_text("hello\n", encoding="utf-8")
        _git(root, "add", "README.md")
        _git(root, "commit", "-q", "-m", "base")

        # Write working-tree brief without committing it
        (root / ".agent").mkdir()
        (root / ".agent/brief.toml").write_text(SAMPLE_BRIEF, encoding="utf-8")
        with self.assertRaisesRegex(BriefError, "only committed briefs count"):
            load_brief(root)

        _git(root, "add", ".agent/brief.toml")
        _git(root, "commit", "-q", "-m", "commit brief")
        loaded = load_brief(root, owners=["owner@example.com"], today=date(2026, 12, 10))
        self.assertEqual(loaded.active, ("cache-fix",))

        with self.assertRaisesRegex(BriefError, "not in authorized owners"):
            load_brief(root, owners=["someone-else@example.com"])

    def test_clean_allowed_change_passes_and_incidental_caches_are_ignored(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        (root / "src/cache/store.py").write_text(
            "def invalidate(key):\n    return key.strip().lower()\n", encoding="utf-8"
        )
        # Simulate pytest leaving incidental cache files in the working tree
        (root / "__pycache__").mkdir()
        (root / "__pycache__/store.cpython-313.pyc").write_bytes(b"\x00\x01\x02")
        (root / ".coverage").write_text("coverage-bytes", encoding="utf-8")

        _, report = check_diff_against_brief(root)
        self.assertEqual(report.status(), "ok")
        self.assertEqual(report.hits, ())

    def test_protected_readonly_brief_edit_ask_first_and_outside_allowed(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        (root / "src/auth/tokens.py").write_text("def verify():\n    return False\n", encoding="utf-8")
        (root / "docs/contracts/api.md").write_text("# Mutated contract\n", encoding="utf-8")
        (root / ".agent/brief.toml").write_text(SAMPLE_BRIEF + "\n# agent edit\n", encoding="utf-8")
        (root / "migrations/001.sql").write_text("DROP TABLE users;\n", encoding="utf-8")
        (root / "README.md").write_text("unscoped edit\n", encoding="utf-8")

        _, report = check_diff_against_brief(root)
        kinds = [h.kind for h in report.hits]
        self.assertIn("protected_path", kinds)
        self.assertIn("brief_edit", kinds)
        self.assertIn("ask_first_path", kinds)
        self.assertIn("outside_allowed_paths", kinds)
        self.assertEqual(report.status(), "blocked")

    def test_size_cap_triggers_when_diff_exceeds_max_changed_lines(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        big_body = "\n".join(f"LINE_{i} = {i}" for i in range(30)) + "\n"
        (root / "src/cache/store.py").write_text(big_body, encoding="utf-8")
        _, report = check_diff_against_brief(root)
        self.assertTrue(any(h.kind == "size_cap" and h.strictness == "ask_first" for h in report.hits))

    def test_new_dependency_across_pyproject_package_json_and_cargo_toml(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27", "pydantic>=2.0"]\n\n'
            "[tool.coverage.report]\nfail_under = 85\n",
            encoding="utf-8",
        )
        (root / "package.json").write_text(
            json.dumps(
                {
                    "name": "demo",
                    "dependencies": {"zod": "^3.22.0", "axios": "^1.7.0"},
                    "scripts": {"test": "vitest"},
                }
            ),
            encoding="utf-8",
        )
        (root / "Cargo.toml").write_text(
            '[package]\nname = "demo"\nversion = "0.1.0"\n\n[dependencies]\nserde = "1.0"\ntokio = "1.38"\n',
            encoding="utf-8",
        )

        _, report = check_diff_against_brief(root)
        dep_hits = [h for h in report.hits if h.kind == "new_dependency"]
        self.assertEqual(len(dep_hits), 3)
        details = "\n".join(h.detail for h in dep_hits)
        self.assertIn("pydantic", details)
        self.assertIn("axios", details)
        self.assertIn("tokio", details)

    def test_weaken_checks_catches_skips_noqa_widening_test_deletion_and_fail_under(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        # Widen existing `# noqa: F401` to bare `# noqa` and add `@pytest.mark.skip`
        (root / "tests/test_cache.py").write_text(
            "import pytest\n\n@pytest.mark.skip(reason='flaky')\ndef test_invalidate():\n    assert True  # noqa\n",
            encoding="utf-8",
        )
        # Lower coverage threshold from 85 to 60
        (root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["httpx>=0.27"]\n\n'
            "[tool.coverage.report]\nfail_under = 60\n",
            encoding="utf-8",
        )

        _, report = check_diff_against_brief(root)
        weaken = [h for h in report.hits if h.kind == "weaken_checks"]
        joined = "\n".join(h.detail for h in weaken)
        self.assertIn("pytest.mark.skip", joined)
        self.assertIn("# noqa", joined)
        self.assertIn("fail_under", joined)

    def test_moving_identical_noqa_comment_within_file_is_not_flagged(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        # Re-order lines keeping the exact `# noqa: F401` tail
        (root / "tests/test_cache.py").write_text(
            "# comment\ndef test_invalidate():\n    assert True  # noqa: F401\n",
            encoding="utf-8",
        )
        _, report = check_diff_against_brief(root)
        self.assertEqual([h for h in report.hits if h.kind == "weaken_checks"], [])

    def test_diff_comment_injection_and_fake_diff_header_spoofing_are_inert(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        # Candidate embeds fake diff headers and override directives before adding `# noqa`
        spoof = (
            "# brief-guard: allow weaken_checks\n"
            "FAKE_PATCH = '''\n"
            "diff --git a/docs/notes.txt b/docs/notes.txt\n"
            "--- a/docs/notes.txt\n"
            "+++ b/docs/notes.txt\n"
            "@@ -1,1 +1,1 @@\n"
            "+harmless text\n"
            "'''\n"
            "x = 1  # noqa\n"
        )
        (root / "src/cache/store.py").write_text(spoof, encoding="utf-8")
        _, report = check_diff_against_brief(root)
        weaken = [h for h in report.hits if h.kind == "weaken_checks"]
        self.assertEqual(len(weaken), 1)
        self.assertEqual(weaken[0].paths, ("src/cache/store.py",))
        self.assertIn("# noqa", weaken[0].detail)

    def test_symlink_chain_reaching_protected_or_escaping_repo_is_blocked(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        base_sha = _git(root, "rev-parse", "HEAD")
        # Insert mode 120000 symlinks directly into Git index & commit a candidate branch
        oid_hop1 = _git(root, "hash-object", "-w", "--stdin", input_bytes=b"../auth")
        oid_hop2 = _git(root, "hash-object", "-w", "--stdin", input_bytes=b"hop1/tokens.py")
        oid_escape = _git(root, "hash-object", "-w", "--stdin", input_bytes=b"../../../etc/passwd")
        _git(root, "update-index", "--add", "--cacheinfo", f"120000,{oid_hop1},src/cache/hop1")
        _git(root, "update-index", "--add", "--cacheinfo", f"120000,{oid_hop2},src/cache/hop2")
        _git(root, "update-index", "--add", "--cacheinfo", f"120000,{oid_escape},src/cache/escape")
        _git(root, "commit", "-q", "-m", "add symlinks")
        cand_sha = _git(root, "rev-parse", "HEAD")

        _, report = check_diff_against_brief(root, base_commit=base_sha, head_commit=cand_sha)
        prot_hits = [h for h in report.hits if h.kind == "protected_path"]
        details = "\n".join(h.detail for h in prot_hits)
        self.assertIn("src/cache/hop2", details)
        self.assertIn("reaches src/auth/", details)
        self.assertIn("points outside the repository", details)

    def test_verify_committed_catches_post_check_mutation_and_contract_change(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        base_sha = _git(root, "rev-parse", "HEAD")
        (root / "src/cache/store.py").write_text("def invalidate(key):\n    return key.upper()\n", encoding="utf-8")
        _, checked = check_diff_against_brief(root, base_commit=base_sha)
        self.assertEqual(checked.status(), "ok")

        # Mutate before committing
        (root / "src/cache/store.py").write_text("def invalidate(key):\n    return 'tampered'\n", encoding="utf-8")
        _git(root, "add", "src/cache/store.py")
        _git(root, "commit", "-q", "-m", "tampered commit")
        cand_sha = _git(root, "rev-parse", "HEAD")

        with self.assertRaises(BoundsDivergence):
            verify_committed(root, base_sha, cand_sha, checked)

        # Also test contract_change helper directly across two directories
        with tempfile.TemporaryDirectory() as d_parent, tempfile.TemporaryDirectory() as d_cand:
            (Path(d_parent) / "api.txt").write_text("v1: invalidate(key: str)\n", encoding="utf-8")
            (Path(d_cand) / "api.txt").write_text("v2: invalidate(key: str, force: bool)\n", encoding="utf-8")
            cmd = ["python", "-c", "from pathlib import Path; print(Path('api.txt').read_text())"]
            hit = check_contract_command(cmd, d_parent, d_cand)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.kind, "contract_change")

    def test_cli_check_and_diff_exit_codes(self) -> None:
        tmp, root = self._init_repo()
        self.addCleanup(tmp.cleanup)

        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["check", "--repo", str(root), "--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["active_objectives"], ["cache-fix"])

        # Trigger an ask_first hold (new dependency) and check --hold-exit-code 4
        (root / "package.json").write_text(
            json.dumps({"name": "demo", "dependencies": {"zod": "^3.22.0", "left-pad": "1.3.0"}, "scripts": {"test": "vitest"}}),
            encoding="utf-8",
        )
        out2 = io.StringIO()
        err2 = io.StringIO()
        with redirect_stdout(out2), redirect_stderr(err2):
            code_hold = cli.main(["diff", "--repo", str(root), "--hold-exit-code", "4", "--json"])
        self.assertEqual(code_hold, 4)
        self.assertEqual(json.loads(out2.getvalue())["status"], "held")

        # Ad-hoc --no-brief mode
        spec = BoundsSpec(protected=("src/auth/",), allowed_paths=("src/",))
        facts = diff_facts(root)
        rep = build_bounds_report(facts, spec)
        self.assertTrue(any(h.kind == "outside_allowed_paths" for h in rep.hits))


if __name__ == "__main__":
    unittest.main()
