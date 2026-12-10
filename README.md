# `brief-guard` — Deterministic Authority & Git-Diff Policy Gate for Coding Agents

Prompts telling a coding agent *"don't touch `src/auth/`, don't add dependencies, and don't weaken tests"* degrade as tasks grow longer and models grow more autonomous. `brief-guard` turns those repository boundaries into a **zero-LLM, zero-external-dependency Python 3.11+ CLI and library** driven by a committed `.agent/brief.toml`.

## Why It Exists

1. **Committed-only owner authority.** `brief-guard` reads `.agent/brief.toml` exclusively from a committed Git tree (`git show <base>:.agent/brief.toml`), optionally verifying the commit author against `--owner`. An agent cannot loosen its own fence by editing `.agent/brief.toml` in the working tree, and any diff touching `.agent/` is unconditionally rejected (`brief_edit`).
2. **Fail-closed schema.** Unknown keys in `.agent/brief.toml` are rejected loudly (`BriefError`), collecting *every* schema problem in one pass so a misspelled `prohibit` or `protected` key never fails open.
3. **Eight deterministic Git-diff detectors.**
   - `protected_path` (`prohibit`): blocks direct edits, renames, and multi-hop symlink chains (up to 40 hops) reaching `protected` or `read_only` prefixes, `.git`, or paths outside the repository.
   - `brief_edit` (`prohibit`): blocks edits or symlinks targeting `.agent/`.
   - `ask_first_path` (`ask_first`): holds edits to human-gated paths (for example `migrations/`).
   - `outside_allowed_paths` (default `prohibit`): restricts edits to the intersection of active objective `allowed_paths`.
   - `size_cap` (default `ask_first`): enforces `max_changed_lines` across non-binary diffs.
   - `new_dependency` (default `ask_first`): parses base and head manifests (`pyproject.toml`, `setup.cfg`, `requirements*.txt`, `package.json`, `Cargo.toml`, `go.mod`) rather than grepping diffs—pooling across workspace manifests while catching new packages, changed VCS/URL sources, and custom package indexes.
   - `weaken_checks` (default `ask_first`): catches deleted or moved test files, CI/linter config edits (`.github/workflows/`, `[tool.pytest]`, `[tool.ruff]`, `package.json` test scripts), NUL-byte binary smuggling, lowered `fail_under` coverage thresholds, and net-added skip/suppression markers (`pytest.mark.skip`, `# noqa`, `# type: ignore`, `# pragma: no cover`, `eslint-disable`, `@ts-ignore`, `#[ignore]`, `//nolint`) via multiset subtraction.
   - `contract_change` (default `ask_first`): diffs stdout of an argv contract command between parent and candidate trees.
4. **Anti-smuggling hardening.** Scrubs `GIT_DIR` / `GIT_INDEX_FILE` redirect variables, snapshots the working tree in a disposable temporary index (filtering `__pycache__`, `.coverage`, `.pytest_cache`), pins `GIT_ATTR_SOURCE` to the base commit so `.gitattributes` `*.py -diff` tricks cannot hide code, and uses a hunk-line-counting patch parser so `+diff --git` or `+--- a/fake.py` lines inside code cannot spoof file headers.

## Quick Start

Requires **Python 3.11+** and **Git** (standard library only; zero third-party packages).

```bash
# 1. Validate a standalone brief file before committing
python -m brief_guard check --file example.brief.toml

# 2. Validate the committed .agent/brief.toml at HEAD
python -m brief_guard check --repo /path/to/repo --owner maintainer@example.com

# 3. Gate an uncommitted agent working tree (or --base main --head feature-branch)
python -m brief_guard diff --repo /path/to/repo --base HEAD --json

# 4. Ad-hoc CI check without a committed brief
python -m brief_guard diff --repo /path/to/repo --base main --no-brief \
  --protect src/auth/ --allow-path src/ --allow-path tests/ --max-lines 300
```

### Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Valid brief (`check`) or clean diff with zero hits (`diff`) |
| `1` | Blocking (`prohibit`) violation—or `ask_first` hold under default strict CI mode |
| `2` | Invalid/missing `.agent/brief.toml`, unauthorized owner, or invalid Git revision |
| `4` | Optional distinct exit code for `ask_first`-only holds when `--hold-exit-code 4` is passed |

## Running the Test Suite

```bash
python -m unittest discover -s tests -v
```

## Architecture & Companion Book

`brief-guard` is one of five zero-dependency Python production kits accompanying ***[Engineering Long-Horizon AI Agents: Harnesses, State, Recovery, and Verification for Software Work](https://toadxaston.gumroad.com/l/engineering-long-horizon-ai-agents)*** by Todd Aston.

## License

MIT License — Copyright (c) 2026 Todd Aston. See `LICENSE`.
