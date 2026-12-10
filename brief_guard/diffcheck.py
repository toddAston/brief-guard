"""Deterministic Git-diff policy detectors.

Every detector operates strictly on facts extracted from Git tree objects and
structured manifest/patch parsers. Nothing inside a candidate diff is ever read
as an instruction or override directive.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
import configparser
from dataclasses import dataclass, field
import difflib
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import tomllib
from typing import Any
from urllib.parse import urlsplit, urlunsplit
import uuid

from brief_guard.load import clean_git_env
from brief_guard.model import is_protected
from brief_guard.vocabulary import (
    BOUND_KINDS,
    BRIEF_DIR,
    DEFAULT_STRICTNESS,
    FIXED_STRICTNESS,
)

INCIDENTAL_PATHS: tuple[str, ...] = (
    "__pycache__/*",
    "*/__pycache__/*",
    "*.pyc",
    "*.pyo",
    ".pytest_cache/*",
    "*/.pytest_cache/*",
    ".ruff_cache/*",
    "*/.ruff_cache/*",
    ".mypy_cache/*",
    "*/.mypy_cache/*",
    ".hypothesis/*",
    "*/.hypothesis/*",
    ".tox/*",
    ".nox/*",
    "htmlcov/*",
    "*/htmlcov/*",
    ".coverage",
    "*/.coverage",
    ".coverage.*",
    "*/.coverage.*",
    "*.egg-info/*",
    ".DS_Store",
    "*/.DS_Store",
)

_SYMLINK_HOPS = 40
_DIFF_LINE_CAP = 40
_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


class DiffFactsError(ValueError):
    """Raised when Git revisions or diff state cannot be inspected safely."""


def digest_text(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str  # "A", "M", "D", "R"
    old_path: str | None = None
    added: int = 0
    removed: int = 0
    binary: bool = False
    symlink_target: str | None = None

    def touched(self) -> tuple[str, ...]:
        if self.status == "R" and self.old_path:
            return (self.old_path, self.path)
        return (self.path,)

    def describe(self) -> str:
        if self.status == "R" and self.old_path:
            return f"renames {self.old_path} -> {self.path}"
        verbs = {"A": "adds", "M": "modifies", "D": "deletes"}
        return f"{verbs.get(self.status, 'touches')} {self.path}"


@dataclass(frozen=True)
class DiffFacts:
    base_commit: str
    head_commit: str | None
    files: tuple[ChangedFile, ...]
    patch: str
    read_base: Callable[[str], str | None]
    read_head: Callable[[str], str | None]
    read_head_link: Callable[[str], str | None] | None = None


@dataclass(frozen=True)
class BoundsSpec:
    protected: tuple[str, ...] = ()
    ask_first_paths: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    max_changed_lines: int | None = None
    strictness: Mapping[str, str] = field(default_factory=dict)
    contract_command: tuple[str, ...] | None = None

    def level(self, kind: str) -> str:
        if kind in FIXED_STRICTNESS:
            return FIXED_STRICTNESS[kind]
        return self.strictness.get(kind, DEFAULT_STRICTNESS.get(kind, "ask_first"))

    def applies(self, kind: str) -> bool:
        if self.level(kind) == "allow":
            return False
        if kind == "outside_allowed_paths":
            return bool(self.allowed_paths)
        if kind == "size_cap":
            return self.max_changed_lines is not None
        if kind == "contract_change":
            return self.contract_command is not None
        return True

    def digest(self) -> str:
        payload = {
            "protected": list(self.protected),
            "ask_first_paths": list(self.ask_first_paths),
            "allowed_paths": list(self.allowed_paths),
            "max_changed_lines": self.max_changed_lines,
            "strictness": {k: self.level(k) for k in BOUND_KINDS},
            "contract_command": list(self.contract_command) if self.contract_command else None,
        }
        return digest_text(_canonical_json(payload))


@dataclass(frozen=True)
class BoundHit:
    kind: str
    strictness: str
    paths: tuple[str, ...]
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "strictness": self.strictness,
            "paths": list(self.paths),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class BoundsReport:
    id: str
    base_commit: str
    head_commit: str | None
    diff_digest: str
    spec_digest: str
    hits: tuple[BoundHit, ...]
    checked_kinds: tuple[str, ...]

    def blocking(self) -> list[BoundHit]:
        return [h for h in self.hits if h.strictness == "prohibit"]

    def held(self) -> list[BoundHit]:
        return [h for h in self.hits if h.strictness == "ask_first"]

    def status(self) -> str:
        if self.blocking():
            return "blocked"
        if self.held():
            return "held"
        return "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status(),
            "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "diff_digest": self.diff_digest,
            "spec_digest": self.spec_digest,
            "checked_kinds": list(self.checked_kinds),
            "blocking_count": len(self.blocking()),
            "held_count": len(self.held()),
            "hits": [h.to_dict() for h in self.hits],
        }


# ---------------------------------------------------------------------------
# Git tree & diff extraction
# ---------------------------------------------------------------------------


def _git_bytes(
    repo: Path, args: Sequence[str], *, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo,
        env=clean_git_env(extra_env),
        capture_output=True,
        check=False,
    )


def _resolve_commit(repo: Path, rev: str) -> str:
    res = _git_bytes(repo, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    if res.returncode != 0:
        raise DiffFactsError(f"cannot resolve commit {rev!r} in {repo}")
    return res.stdout.decode("utf-8", "replace").strip()


def _snapshot_worktree_to_tree(repo: Path, base_sha: str, *, ignore_incidental: bool) -> str:
    with tempfile.TemporaryDirectory(prefix="brief-guard-idx-") as tmp:
        idx_env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        rt = _git_bytes(repo, ["read-tree", base_sha], extra_env=idx_env)
        if rt.returncode != 0:
            raise DiffFactsError(f"git read-tree failed: {rt.stderr.decode('utf-8', 'replace')}")
        add = _git_bytes(repo, ["add", "-A"], extra_env=idx_env)
        if add.returncode != 0:
            raise DiffFactsError(f"git add -A failed: {add.stderr.decode('utf-8', 'replace')}")
        if ignore_incidental:
            _git_bytes(
                repo,
                ["reset", "-q", base_sha, "--", *INCIDENTAL_PATHS],
                extra_env=idx_env,
            )
        wt = _git_bytes(repo, ["write-tree"], extra_env=idx_env)
        if wt.returncode != 0:
            raise DiffFactsError(f"git write-tree failed: {wt.stderr.decode('utf-8', 'replace')}")
        return wt.stdout.decode("utf-8", "replace").strip()


def _tree_blob_reader(repo: Path, treeish: str) -> Callable[[str], str | None]:
    cache: dict[str, str | None] = {}

    def read_blob(rel_path: str) -> str | None:
        if rel_path in cache:
            return cache[rel_path]
        ls = _git_bytes(
            repo,
            ["ls-tree", "-z", treeish, "--", rel_path],
            extra_env={"GIT_LITERAL_PATHSPECS": "1"},
        )
        if ls.returncode != 0 or not ls.stdout:
            cache[rel_path] = None
            return None
        entry = ls.stdout.split(b"\x00", 1)[0]
        meta, _, _ = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) < 3 or parts[0] == b"120000" or parts[1] != b"blob":
            cache[rel_path] = None
            return None
        oid = parts[2].decode("ascii", "replace")
        blob = _git_bytes(repo, ["cat-file", "blob", oid])
        if blob.returncode != 0 or b"\x00" in blob.stdout:
            cache[rel_path] = None
            return None
        try:
            text = blob.stdout.decode("utf-8")
        except UnicodeDecodeError:
            cache[rel_path] = None
            return None
        cache[rel_path] = text
        return text

    return read_blob


def _tree_link_reader(repo: Path, treeish: str) -> Callable[[str], str | None]:
    cache: dict[str, str | None] = {}

    def read_link(rel_path: str) -> str | None:
        if rel_path in cache:
            return cache[rel_path]
        ls = _git_bytes(
            repo,
            ["ls-tree", "-z", treeish, "--", rel_path],
            extra_env={"GIT_LITERAL_PATHSPECS": "1"},
        )
        if ls.returncode != 0 or not ls.stdout:
            cache[rel_path] = None
            return None
        entry = ls.stdout.split(b"\x00", 1)[0]
        meta, _, _ = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) < 3 or parts[0] != b"120000":
            cache[rel_path] = None
            return None
        oid = parts[2].decode("ascii", "replace")
        blob = _git_bytes(repo, ["cat-file", "blob", oid])
        if blob.returncode != 0:
            cache[rel_path] = None
            return None
        target = blob.stdout.decode("utf-8", "replace")
        cache[rel_path] = target
        return target

    return read_link


def diff_facts(
    repo: str | Path,
    base_commit: str = "HEAD",
    head_commit: str | None = None,
    *,
    ignore_incidental: bool = True,
) -> DiffFacts:
    """Extract immutable diff facts between ``base_commit`` and ``head_commit`` (or working tree)."""
    root = Path(repo).resolve()
    base_sha = _resolve_commit(root, base_commit)
    if head_commit is not None:
        head_sha: str | None = _resolve_commit(root, head_commit)
        target_tree = head_sha
    else:
        head_sha = None
        target_tree = _snapshot_worktree_to_tree(root, base_sha, ignore_incidental=ignore_incidental)

    diff_env = {"GIT_ATTR_SOURCE": base_sha}
    common_flags = ("-M", "--no-ext-diff", "--no-textconv", "--no-color")

    raw_res = _git_bytes(root, ["diff", *common_flags, "--raw", "-z", base_sha, target_tree], extra_env=diff_env)
    num_res = _git_bytes(root, ["diff", *common_flags, "--numstat", "-z", base_sha, target_tree], extra_env=diff_env)
    patch_res = _git_bytes(root, ["diff", *common_flags, "--unified=3", base_sha, target_tree], extra_env=diff_env)
    if raw_res.returncode != 0 or num_res.returncode != 0 or patch_res.returncode != 0:
        raise DiffFactsError("git diff failed while building DiffFacts")

    read_link = _tree_link_reader(root, target_tree)

    # Parse --numstat -z
    stats: dict[str, tuple[int, int, bool]] = {}
    ntokens = num_res.stdout.split(b"\x00")
    ni = 0
    while ni < len(ntokens) and ntokens[ni]:
        rec = ntokens[ni].decode("utf-8", "replace")
        ni += 1
        parts = rec.split("\t", 2)
        if len(parts) < 3:
            continue
        add_s, rem_s, path_part = parts
        if path_part == "":
            # Rename in -z numstat: old_path \0 new_path \0
            old_p = ntokens[ni].decode("utf-8", "replace") if ni < len(ntokens) else ""
            new_p = ntokens[ni + 1].decode("utf-8", "replace") if ni + 1 < len(ntokens) else ""
            ni += 2
            key = new_p or old_p
        else:
            key = path_part
        if add_s == "-" or rem_s == "-":
            stats[key] = (0, 0, True)
        else:
            stats[key] = (int(add_s), int(rem_s), False)

    # Parse --raw -z
    files: list[ChangedFile] = []
    rtokens = raw_res.stdout.split(b"\x00")
    ri = 0
    while ri < len(rtokens) and rtokens[ri]:
        meta = rtokens[ri].decode("utf-8", "replace")
        ri += 1
        # format: :oldmode newmode oldsha newsha status[score]
        fields = meta.lstrip(":").split()
        if len(fields) < 5:
            continue
        new_mode = fields[1]
        status_code = fields[4][0]
        first_path = rtokens[ri].decode("utf-8", "replace") if ri < len(rtokens) else ""
        ri += 1
        old_path: str | None = None
        if status_code in ("R", "C"):
            second_path = rtokens[ri].decode("utf-8", "replace") if ri < len(rtokens) else ""
            ri += 1
            old_path = first_path
            path = second_path
            status = "R" if status_code == "R" else "A"
        else:
            path = first_path
            status = status_code if status_code in ("A", "M", "D") else "M"

        if ignore_incidental and head_sha is not None and _is_incidental_path(path):
            continue

        added, removed, binary = stats.get(path, (0, 0, False))
        sym_target = read_link(path) if (new_mode == "120000" and status != "D") else None
        files.append(
            ChangedFile(
                path=path,
                status=status,
                old_path=old_path,
                added=added,
                removed=removed,
                binary=binary,
                symlink_target=sym_target,
            )
        )

    return DiffFacts(
        base_commit=base_sha,
        head_commit=head_sha,
        files=tuple(files),
        patch=patch_res.stdout.decode("utf-8", "replace"),
        read_base=_tree_blob_reader(root, base_sha),
        read_head=_tree_blob_reader(root, target_tree),
        read_head_link=read_link,
    )


def _is_incidental_path(rel: str) -> bool:
    parts = PurePosixPath(rel).parts
    name = PurePosixPath(rel).name
    if any(
        p in {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".hypothesis", ".tox", ".nox", "htmlcov"}
        or p.endswith(".egg-info")
        for p in parts
    ):
        return True
    if name in {".coverage", ".DS_Store"} or name.startswith(".coverage.") or name.endswith((".pyc", ".pyo")):
        return True
    return False


# ---------------------------------------------------------------------------
# Hunk-count patch parser (immune to header spoofing & comment injection)
# ---------------------------------------------------------------------------


@dataclass
class _PatchSection:
    path: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)


def _patch_sections(patch: str) -> dict[str, _PatchSection]:
    sections: dict[str, _PatchSection] = {}
    current: _PatchSection | None = None
    old_left = 0
    new_left = 0

    for raw_line in patch.splitlines():
        if old_left > 0 or new_left > 0:
            if raw_line.startswith("\\"):
                continue
            if raw_line.startswith("+") and new_left > 0:
                if current is not None:
                    current.added.append(raw_line[1:])
                new_left -= 1
                continue
            if raw_line.startswith("-") and old_left > 0:
                if current is not None:
                    current.removed.append(raw_line[1:])
                old_left -= 1
                continue
            if raw_line.startswith(" ") and old_left > 0 and new_left > 0:
                old_left -= 1
                new_left -= 1
                continue
            old_left = 0
            new_left = 0

        if raw_line.startswith("diff --git "):
            current = None
            continue
        if raw_line.startswith("+++ "):
            target = raw_line[4:]
            if target != "/dev/null":
                path = target[2:] if target.startswith("b/") else target
                current = sections.setdefault(path, _PatchSection(path=path))
            continue
        if raw_line.startswith("--- ") and current is None:
            src = raw_line[4:]
            if src != "/dev/null":
                path = src[2:] if src.startswith("a/") else src
                current = sections.setdefault(path, _PatchSection(path=path))
            continue
        if raw_line.startswith("@@ "):
            m = _HUNK_RE.match(raw_line)
            if m:
                old_left = int(m.group(1)) if m.group(1) is not None else 1
                new_left = int(m.group(2)) if m.group(2) is not None else 1

    return sections


# ---------------------------------------------------------------------------
# Symlink chain escape detection
# ---------------------------------------------------------------------------


def _link_destination(
    link: str, target: str, read_link: Callable[[str], str | None] | None
) -> tuple[str | None, str]:
    if not target:
        return (None, "has an empty target")
    if target.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", target):
        return (None, "points outside the repository")

    parts = [p for p in PurePosixPath(link).parent.parts if p not in ("", ".")]
    pending = target.replace("\\", "/").split("/")
    hops = 0

    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return (None, "points outside the repository")
            parts.pop()
            continue
        parts.append(part)
        if read_link is not None:
            nested = read_link("/".join(parts))
            if nested is not None:
                hops += 1
                if hops > _SYMLINK_HOPS:
                    return (None, "cannot be resolved (a symlink loop)")
                parts.pop()
                if not nested or nested.startswith("/") or re.match(r"^[A-Za-z]:[/\\]", nested):
                    return (None, "points outside the repository")
                pending = nested.replace("\\", "/").split("/") + pending

    if ".git" in parts:
        return (None, "points into .git")
    return ("/".join(parts), "")


def _reached_prefixes(destination: str, prefixes: Sequence[str]) -> list[str]:
    hit: list[str] = []
    for prefix in prefixes:
        clean = prefix.strip("/")
        if not clean:
            continue
        if is_protected(destination, (prefix,)) or destination == "" or clean.startswith(destination + "/"):
            if prefix not in hit:
                hit.append(prefix)
    return hit


def _symlink_hits(
    cf: ChangedFile,
    facts: DiffFacts,
    prefixes: Sequence[str],
    *,
    kind: str,
    strictness: str,
    fail_on_escape: bool,
) -> list[BoundHit]:
    if cf.symlink_target is None or cf.status == "D":
        return []
    dest, why = _link_destination(cf.path, cf.symlink_target, facts.read_head_link)
    if dest is None:
        if fail_on_escape:
            return [
                BoundHit(
                    kind=kind,
                    strictness=strictness,
                    paths=(cf.path,),
                    detail=f"symlink {cf.path} -> {cf.symlink_target!r} {why}",
                )
            ]
        return []
    matched = _reached_prefixes(dest, prefixes)
    if matched:
        return [
            BoundHit(
                kind=kind,
                strictness=strictness,
                paths=(cf.path,),
                detail=f"symlink {cf.path} -> {cf.symlink_target!r} reaches {', '.join(matched)}",
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Ecosystem dependency parsers (new_dependency)
# ---------------------------------------------------------------------------

_PEP508_NAME_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)")
_DIRECT_REF_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[[^\]]*\])?\s*@")
_VCS_PREFIXES = ("git+", "hg+", "svn+", "bzr+", "file:")
_EGG_RE = re.compile(r"[#&]egg=([A-Za-z0-9._-]+)")
_MARKER_PREFIX_RE = re.compile(
    r"^\s*(?:python_(?:full_)?version|os[._]name|sys[._]platform|platform[._]\w+|implementation[._]\w+|extra)\b|^\s*[\"'(]"
)


@dataclass
class _Deps:
    names: set[str] = field(default_factory=set)
    known: set[str] = field(default_factory=set)
    sources: dict[tuple[str, str], str] = field(default_factory=dict)
    settings: dict[tuple[str, str], str] = field(default_factory=dict)


def _pypi_normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _location_identity(value: str) -> str:
    if "://" not in value:
        return value
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    path = parts.path
    if parts.scheme.startswith(("git+", "hg+", "svn+", "bzr+")) and "@" in path:
        path = path.rsplit("@", 1)[0]
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], path, "", ""))


def _python_req_name(spec: str) -> str | None:
    text = spec.strip()
    if not text or text.startswith((".", "/", "~")):
        return None
    direct = _DIRECT_REF_RE.match(text)
    if direct:
        return _pypi_normalize(direct.group(1))
    first = text.split()[0]
    if "://" in first or first.startswith(_VCS_PREFIXES):
        egg = _EGG_RE.search(text)
        return _pypi_normalize(egg.group(1)) if egg else _location_identity(first)
    m = _PEP508_NAME_RE.match(text)
    return _pypi_normalize(m.group(1)) if m else None


def _python_req_source(spec: str) -> str | None:
    text = spec.strip()
    direct = _DIRECT_REF_RE.match(text)
    rest = text[direct.end():].split() if direct else text.split()[:1]
    if not rest:
        return None
    first = rest[0]
    if direct or "://" in first or first.startswith(_VCS_PREFIXES):
        return first
    return None


def _add_python_specs(deps: _Deps, specs: Iterable[str]) -> None:
    for spec in specs:
        name = _python_req_name(spec)
        if not name:
            continue
        deps.names.add(name)
        deps.known.add(name)
        src = _python_req_source(spec)
        if src is not None:
            loc = _location_identity(src)
            deps.sources[(name, loc)] = f"{name} ({loc})"


def _manifest_ecosystem(rel_path: str) -> str | None:
    p = PurePosixPath(rel_path)
    name = p.name
    lower = name.lower()
    if name == "pyproject.toml" or name == "setup.cfg":
        return "python"
    if lower.endswith((".txt", ".in")) and (
        "requirements" in lower
        or lower.startswith("constraints")
        or p.parent.name.lower() == "requirements"
    ):
        return "python"
    if name == "package.json":
        return "npm"
    if name == "Cargo.toml":
        return "cargo"
    if name == "go.mod":
        return "go"
    return None


def _parse_pyproject_deps(text: str) -> _Deps:
    data = tomllib.loads(text)
    deps = _Deps()
    project = data.get("project") or {}
    if not isinstance(project, Mapping):
        raise ValueError("[project] must be a table")
    if "dependencies" in project:
        if not isinstance(project["dependencies"], list):
            raise ValueError("[project].dependencies must be a list")
        _add_python_specs(deps, [x for x in project["dependencies"] if isinstance(x, str)])
    opt = project.get("optional-dependencies") or {}
    if isinstance(opt, Mapping):
        for group_specs in opt.values():
            if not isinstance(group_specs, list):
                raise ValueError("optional-dependencies group must be a list")
            _add_python_specs(deps, [x for x in group_specs if isinstance(x, str)])

    dep_groups = data.get("dependency-groups") or {}
    if isinstance(dep_groups, Mapping):
        for gval in dep_groups.values():
            if isinstance(gval, list):
                _add_python_specs(deps, [x for x in gval if isinstance(x, str)])

    build_sys = data.get("build-system") or {}
    if isinstance(build_sys, Mapping) and isinstance(build_sys.get("requires"), list):
        _add_python_specs(deps, [x for x in build_sys["requires"] if isinstance(x, str)])

    tool = data.get("tool") or {}
    if isinstance(tool, Mapping):
        uv = tool.get("uv") or {}
        if isinstance(uv, Mapping):
            if isinstance(uv.get("dev-dependencies"), list):
                _add_python_specs(deps, [x for x in uv["dev-dependencies"] if isinstance(x, str)])
            for k in ("index-url", "extra-index-url", "find-links"):
                if k in uv:
                    sig = _canonical_json(uv[k])
                    deps.settings[("index", f"uv.{k}={sig}")] = f"changes package index setting [tool.uv].{k}"
            if "index" in uv:
                sig = _canonical_json(uv["index"])
                deps.settings[("index", f"uv.index={sig}")] = "changes [[tool.uv.index]]"
            if isinstance(uv.get("sources"), Mapping):
                for sname, sval in uv["sources"].items():
                    norm = _pypi_normalize(str(sname))
                    sig = _canonical_json(sval)
                    deps.settings[("source", f"uv.sources.{norm}={sig}")] = (
                        f"changes [tool.uv.sources] for {norm}"
                    )

        poetry = tool.get("poetry") or {}
        if isinstance(poetry, Mapping):
            tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
            groups = poetry.get("group") or {}
            if isinstance(groups, Mapping):
                for grp in groups.values():
                    if isinstance(grp, Mapping):
                        tables.append(grp.get("dependencies"))
            for tbl in tables:
                if isinstance(tbl, Mapping):
                    for k, v in tbl.items():
                        if str(k).lower() == "python":
                            continue
                        norm = _pypi_normalize(str(k))
                        deps.names.add(norm)
                        deps.known.add(norm)
                        if isinstance(v, Mapping):
                            where = {
                                sk: _location_identity(str(v[sk]))
                                for sk in ("git", "path", "url", "source")
                                if sk in v
                            }
                            if where:
                                sig = _canonical_json(where)
                                deps.sources[(norm, sig)] = f"{norm} ({sig})"
            if "source" in poetry:
                sig = _canonical_json(poetry["source"])
                deps.settings[("index", f"poetry.source={sig}")] = "changes [[tool.poetry.source]]"

    return deps


def _parse_setup_cfg_deps(text: str) -> _Deps:
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # type: ignore[assignment]
    cp.read_string(text)
    deps = _Deps()

    def _consume(raw: str) -> None:
        stripped = raw.strip()
        if stripped.startswith("file:"):
            files = [f.strip() for f in stripped[5:].split(",") if f.strip()]
            for f in files:
                deps.settings[("include", f)] = f"includes requirements file {f}"
            return
        for line in raw.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            parts = line.split(";")
            cur = parts[0]
            for seg in parts[1:]:
                if _MARKER_PREFIX_RE.match(seg):
                    cur = cur + ";" + seg
                else:
                    _add_python_specs(deps, [cur])
                    cur = seg
            _add_python_specs(deps, [cur])

    if cp.has_section("options"):
        for k, v in cp.items("options"):
            if k.lower().replace("-", "_") in {"install_requires", "setup_requires", "tests_require"}:
                _consume(v)
    if cp.has_section("options.extras_require"):
        for _, v in cp.items("options.extras_require"):
            _consume(v)
    return deps


def _parse_requirements_deps(text: str, rel_path: str) -> _Deps:
    deps = _Deps()
    joined = re.sub(r"\\\r?\n", " ", text)
    parent = PurePosixPath(rel_path).parent
    for raw_line in joined.splitlines():
        line = re.sub(r"(^|\s)#.*$", "", raw_line).strip()
        if not line:
            continue
        tokens = line.split()
        head = tokens[0]
        if head in ("-e", "--editable") and len(tokens) > 1:
            _add_python_specs(deps, [" ".join(tokens[1:])])
            continue
        if head in ("-r", "--requirement", "-c", "--constraint") and len(tokens) > 1:
            inc = str(parent / tokens[1]) if str(parent) != "." else tokens[1]
            deps.settings[("include", inc)] = f"includes requirements file {inc}"
            continue
        if head.startswith(("--requirement=", "--constraint=")):
            target = head.split("=", 1)[1]
            inc = str(parent / target) if str(parent) != "." else target
            deps.settings[("include", inc)] = f"includes requirements file {inc}"
            continue
        if head in ("-i", "--index-url", "--extra-index-url", "-f", "--find-links", "--trusted-host", "--no-index") or head.startswith(
            ("--index-url=", "--extra-index-url=", "--find-links=", "--trusted-host=")
        ):
            deps.settings[("index", line)] = f"changes pip index option: {line}"
            continue
        if head.startswith("-"):
            continue
        _add_python_specs(deps, [line])
    return deps


def _parse_package_json_deps(text: str) -> _Deps:
    data = json.loads(text)
    if not isinstance(data, Mapping):
        raise ValueError("package.json root must be a JSON object")
    deps = _Deps()
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        sec = data.get(section)
        if sec is None:
            continue
        if not isinstance(sec, Mapping):
            raise ValueError(f"package.json {section} must be an object")
        for raw_name, raw_spec in sec.items():
            if not isinstance(raw_spec, str):
                raise ValueError(f"package.json {section}.{raw_name} must be a string")
            spec = raw_spec.strip()
            pkg_name = str(raw_name).strip()
            if spec.startswith("npm:"):
                rest = spec[4:]
                at_idx = rest.rfind("@")
                target_pkg = rest[:at_idx] if at_idx > 0 else rest
                pkg_name = target_pkg or pkg_name
            deps.names.add(pkg_name)
            deps.known.add(pkg_name)
            if (
                spec.startswith(("npm:", "workspace:"))
                or ":" in spec
                or "/" in spec
                or spec.endswith((".tgz", ".tar.gz", ".tar"))
            ):
                clean_src = spec.split("#", 1)[0]
                deps.sources[(pkg_name, clean_src)] = f"{pkg_name} ({clean_src})"
    return deps


def _parse_cargo_deps(text: str) -> _Deps:
    data = tomllib.loads(text)
    deps = _Deps()

    def _scan_table(tbl: Any) -> None:
        if not isinstance(tbl, Mapping):
            return
        for key, val in tbl.items():
            actual = str(key)
            if isinstance(val, Mapping) and isinstance(val.get("package"), str):
                actual = val["package"]
            norm = actual.lower().replace("_", "-")
            deps.names.add(norm)
            deps.known.add(norm)
            if isinstance(val, Mapping):
                where = {
                    sk: _location_identity(str(val[sk]))
                    for sk in ("git", "path", "registry", "registry-index")
                    if sk in val
                }
                if where:
                    sig = _canonical_json(where)
                    deps.sources[(norm, sig)] = f"{norm} ({sig})"

    for sec in ("dependencies", "dev-dependencies", "dev_dependencies", "build-dependencies", "build_dependencies"):
        _scan_table(data.get(sec))
    targets = data.get("target")
    if isinstance(targets, Mapping):
        for tcfg in targets.values():
            if isinstance(tcfg, Mapping):
                for sec in ("dependencies", "dev-dependencies", "dev_dependencies", "build-dependencies", "build_dependencies"):
                    _scan_table(tcfg.get(sec))
    ws = data.get("workspace")
    if isinstance(ws, Mapping):
        _scan_table(ws.get("dependencies"))
    for special in ("patch", "replace"):
        if special in data:
            sig = _canonical_json(data[special])
            deps.settings[(special, sig)] = f"changes Cargo [{special}] configuration"
    return deps


def _parse_go_mod_deps(text: str) -> _Deps:
    deps = _Deps()
    in_block: str | None = None
    for raw in text.splitlines():
        code, _, comment = raw.partition("//")
        indirect = "indirect" in comment.split()
        stripped = code.strip()
        if not stripped:
            continue
        if stripped == ")" and in_block:
            in_block = None
            continue
        if stripped.startswith("require") and stripped.endswith("("):
            in_block = "require"
            continue
        if stripped.startswith("replace") and stripped.endswith("("):
            in_block = "replace"
            continue
        mode = in_block
        body = stripped
        if mode is None:
            if stripped.startswith("require "):
                mode = "require"
                body = stripped[len("require "):].strip()
            elif stripped.startswith("replace "):
                mode = "replace"
                body = stripped[len("replace "):].strip()
        if mode == "require":
            tokens = body.split()
            if tokens:
                mod = tokens[0].strip('"')
                deps.known.add(mod)
                if not indirect:
                    deps.names.add(mod)
        elif mode == "replace":
            norm = " ".join(body.split())
            deps.settings[("replace", norm)] = f"adds or changes go.mod replace: {norm}"
    return deps


def _parse_manifest(rel_path: str, text: str) -> _Deps:
    name = PurePosixPath(rel_path).name
    if name == "pyproject.toml":
        return _parse_pyproject_deps(text)
    if name == "setup.cfg":
        return _parse_setup_cfg_deps(text)
    if name == "package.json":
        return _parse_package_json_deps(text)
    if name == "Cargo.toml":
        return _parse_cargo_deps(text)
    if name == "go.mod":
        return _parse_go_mod_deps(text)
    return _parse_requirements_deps(text, rel_path)


def _detect_new_dependencies(facts: DiffFacts, strictness: str) -> list[BoundHit]:
    manifests = [cf for cf in facts.files if _manifest_ecosystem(cf.path) or (cf.old_path and _manifest_ecosystem(cf.old_path))]
    if not manifests:
        return []

    base_known: dict[str, set[str]] = {}
    base_sources: dict[str, set[tuple[str, str]]] = {}
    base_settings: dict[str, set[tuple[str, str]]] = {}

    for cf in manifests:
        bpath = cf.old_path if (cf.status == "R" and cf.old_path) else cf.path
        eco = _manifest_ecosystem(bpath)
        if not eco or cf.status == "A":
            continue
        btext = facts.read_base(bpath)
        if btext is None:
            continue
        try:
            bdeps = _parse_manifest(bpath, btext)
        except Exception:
            bdeps = _Deps()
        base_known.setdefault(eco, set()).update(bdeps.known)
        base_sources.setdefault(eco, set()).update(bdeps.sources.keys())
        base_settings.setdefault(eco, set()).update(bdeps.settings.keys())

    hits: list[BoundHit] = []
    for cf in manifests:
        if cf.status == "D":
            continue
        eco = _manifest_ecosystem(cf.path)
        if not eco:
            continue
        htext = facts.read_head(cf.path)
        if htext is None:
            hits.append(
                BoundHit(
                    "new_dependency",
                    strictness,
                    (cf.path,),
                    f"could not read {cf.path} as UTF-8 text at head; fails closed",
                )
            )
            continue
        try:
            hdeps = _parse_manifest(cf.path, htext)
        except Exception as exc:
            hits.append(
                BoundHit(
                    "new_dependency",
                    strictness,
                    (cf.path,),
                    f"could not parse {cf.path} at head ({exc}); fails closed",
                )
            )
            continue

        known = base_known.get(eco, set())
        new_names = sorted(hdeps.names - known)
        if new_names:
            hits.append(
                BoundHit(
                    "new_dependency",
                    strictness,
                    (cf.path,),
                    f"adds {eco} dependencies in {cf.path}: {', '.join(new_names)}",
                )
            )

        prev_sources = base_sources.get(eco, set())
        changed_sources = [
            label for key, label in sorted(hdeps.sources.items()) if key[0] in known and key not in prev_sources
        ]
        if changed_sources:
            hits.append(
                BoundHit(
                    "new_dependency",
                    strictness,
                    (cf.path,),
                    f"changes {eco} dependency source in {cf.path}: {', '.join(changed_sources)}",
                )
            )

        prev_settings = base_settings.get(eco, set())
        for key, label in sorted(hdeps.settings.items()):
            if key not in prev_settings:
                hits.append(BoundHit("new_dependency", strictness, (cf.path,), f"{cf.path}: {label}"))

    return hits


# ---------------------------------------------------------------------------
# Check-weakening detectors (weaken_checks)
# ---------------------------------------------------------------------------

_PY_EXT = frozenset({".py", ".pyi"})
_JS_EXT = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"})
_GO_EXT = frozenset({".go"})
_GO_TEST_EXT = frozenset({"_test.go"})
_RS_EXT = frozenset({".rs"})
_SOURCE_SUFFIXES = frozenset(
    {*_PY_EXT, *_JS_EXT, *_GO_EXT, *_RS_EXT, ".rb", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".sh"}
)

_DEDICATED_CHECK_FILES = frozenset(
    {
        ".gitlab-ci.yml",
        "tox.ini",
        "noxfile.py",
        "pytest.ini",
        ".coveragerc",
        ".pre-commit-config.yaml",
        "ruff.toml",
        ".ruff.toml",
        ".flake8",
        "mypy.ini",
        ".mypy.ini",
        ".pylintrc",
        "pylintrc",
        "conftest.py",
    }
)
_CHECK_FILE_PREFIXES = (".eslintrc", "eslint.config.", "jest.config.", "vitest.config.", ".golangci.")

_MarkerDef = tuple[str | None, re.Pattern[str], frozenset[str]]

_SKIP_MARKERS: tuple[_MarkerDef, ...] = (
    ("pytest.mark.skipif", re.compile(r"\bmark\.skipif\b"), _PY_EXT),
    ("pytest.mark.skip", re.compile(r"\bmark\.skip\b"), _PY_EXT),
    ("pytest.mark.xfail", re.compile(r"\bmark\.xfail\b"), _PY_EXT),
    ("pytest.mark.flaky", re.compile(r"\bmark\.flaky\b"), _PY_EXT),
    ("pytest.skip(", re.compile(r"\bpytest\.skip\s*\("), _PY_EXT),
    ("pytest.importorskip(", re.compile(r"\bpytest\.importorskip\s*\("), _PY_EXT),
    ("unittest.skip", re.compile(r"\bunittest\.skip"), _PY_EXT),
    ("unittest.expectedFailure", re.compile(r"\bexpectedFailure\b"), _PY_EXT),
    ("@skip", re.compile(r"@skip\b"), _PY_EXT),
    ("skipTest(", re.compile(r"\.skipTest\s*\("), _PY_EXT),
    ("SkipTest", re.compile(r"\bSkipTest\b"), _PY_EXT),
    (None, re.compile(r"(?<![\w.$])(?:it|describe|test|context|suite)\.(?:skip|only)\b"), _JS_EXT),
    (None, re.compile(r"(?<![\w.$])(?:x|f)(?:it|describe|test)(?=\s*\()"), _JS_EXT),
    ("t.Skip(", re.compile(r"\b[tb]\.Skip(?:f|Now)?\s*\("), _GO_EXT),
    ("//go:build ignore", re.compile(r"^\s*//go:build\s+ignore\b"), _GO_TEST_EXT),
    ("// +build ignore", re.compile(r"^\s*//\s*\+build\s+ignore\b"), _GO_TEST_EXT),
    ("#[ignore]", re.compile(r"#\[ignore\b"), _RS_EXT),
)

_SUPPRESSIONS: tuple[_MarkerDef, ...] = (
    ("# noqa", re.compile(r"#\s*noqa\b", re.IGNORECASE), _PY_EXT),
    ("# type: ignore", re.compile(r"#\s*type:\s*ignore\b"), _PY_EXT),
    ("# pragma: no cover", re.compile(r"#\s*pragma:\s*no\s*cover\b"), _PY_EXT),
    ("# pylint: disable", re.compile(r"#\s*pylint:\s*disable"), _PY_EXT),
    ("# pyright: ignore", re.compile(r"#\s*pyright:\s*ignore\b"), _PY_EXT),
    ("eslint-disable", re.compile(r"eslint-disable"), _JS_EXT),
    ("@ts-ignore", re.compile(r"@ts-ignore\b"), _JS_EXT),
    ("@ts-nocheck", re.compile(r"@ts-nocheck\b"), _JS_EXT),
    ("@ts-expect-error", re.compile(r"@ts-expect-error\b"), _JS_EXT),
    ("istanbul ignore", re.compile(r"\b(?:istanbul|c8|v8)\s+ignore\b"), _JS_EXT),
    ("#[allow(", re.compile(r"#!?\[allow\("), _RS_EXT),
    ("//nolint", re.compile(r"//\s*nolint\b"), _GO_EXT),
)

_FAIL_UNDER_MENTION_RE = re.compile(r"fail[_-]under", re.IGNORECASE)
_FAIL_UNDER_VALUE_RE = re.compile(
    r"fail[_-]under[\"']?\s*[=:]?\s*[\"']?(\d+(?:\.\d+)?)", re.IGNORECASE
)


def _file_kinds(path: str) -> frozenset[str]:
    name = PurePosixPath(path).name.lower()
    suffix = PurePosixPath(name).suffix
    return frozenset({suffix, "_test.go"}) if name.endswith("_test.go") else frozenset({suffix})


def _is_test_path(rel_path: str) -> bool:
    p = PurePosixPath(rel_path)
    if any(part.lower() in {"tests", "test", "spec", "__tests__"} for part in p.parts[:-1]):
        return True
    name = p.name.lower()
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith(("_test.py", "_test.go")):
        return True
    if re.match(r"^.*\.(?:test|spec)\.(?:js|ts|jsx|tsx|mjs|cjs)$", name):
        return True
    return False


def _is_dedicated_check_config(rel_path: str) -> bool:
    norm = rel_path.strip("/")
    if norm.startswith((".github/workflows/", ".circleci/")):
        return True
    name = PurePosixPath(norm).name
    if name in _DEDICATED_CHECK_FILES:
        return True
    return name.startswith(_CHECK_FILE_PREFIXES)


def _is_check_script_name(name: str) -> bool:
    n = name.lower()
    for prefix in ("pre", "post"):
        if n.startswith(prefix) and len(n) > len(prefix):
            stripped = n[len(prefix):]
            if stripped.startswith(("test", "check", "lint", "ci")):
                n = stripped
                break
    if n.startswith("test"):
        return True
    for word in ("test", "tests", "check", "lint", "ci"):
        if n == word or (n.startswith(word) and len(n) > len(word) and n[len(word)] in "-_:."):
            return True
    return False


def _shared_manifest_check_changes(cf: ChangedFile, facts: DiffFacts) -> list[str]:
    if cf.status == "D":
        return []
    name = PurePosixPath(cf.path).name
    bpath = cf.old_path if (cf.status == "R" and cf.old_path) else cf.path
    btext = facts.read_base(bpath) if cf.status != "A" else None
    htext = facts.read_head(cf.path)

    if name == "pyproject.toml":
        if htext is None:
            return [f"unreadable {cf.path} at head"]
        try:
            hdata = tomllib.loads(htext)
        except Exception as exc:
            return [f"unparseable {cf.path} at head ({exc})"]
        bdata: Mapping[str, Any] = {}
        if btext is not None:
            try:
                bdata = tomllib.loads(btext)
            except Exception:
                bdata = {}
        htool = hdata.get("tool") if isinstance(hdata.get("tool"), Mapping) else {}
        btool = bdata.get("tool") if isinstance(bdata.get("tool"), Mapping) else {}
        prefixes = ("pytest", "ruff", "mypy", "coverage", "pyright", "pylint", "tox")
        keys = sorted(
            {k for k in (*htool.keys(), *btool.keys()) if str(k).startswith(prefixes)}
        )
        return [
            f"modifies [tool.{k}] configuration in {cf.path}"
            for k in keys
            if _canonical_json(htool.get(k)) != _canonical_json(btool.get(k))
        ]

    if name == "package.json":
        if htext is None:
            return [f"unreadable {cf.path} at head"]
        try:
            hdata = json.loads(htext)
        except Exception as exc:
            return [f"unparseable {cf.path} at head ({exc})"]
        bdata = {}
        if btext is not None:
            try:
                bdata = json.loads(btext)
            except Exception:
                bdata = {}
        if not isinstance(hdata, Mapping):
            return [f"{cf.path} root is not a JSON object"]
        bmap = bdata if isinstance(bdata, Mapping) else {}
        reasons: list[str] = []
        for top in ("jest", "eslintConfig", "eslintIgnore", "mocha", "ava", "c8", "nyc", "tap"):
            if _canonical_json(hdata.get(top)) != _canonical_json(bmap.get(top)):
                reasons.append(f"modifies {top} config in {cf.path}")
        hscripts = hdata.get("scripts") if isinstance(hdata.get("scripts"), Mapping) else {}
        bscripts = bmap.get("scripts") if isinstance(bmap.get("scripts"), Mapping) else {}
        for sk in sorted({*hscripts.keys(), *bscripts.keys()}):
            if _is_check_script_name(str(sk)) and hscripts.get(sk) != bscripts.get(sk):
                reasons.append(f"modifies scripts.{sk} in {cf.path}")
        return reasons

    return []


def _marker_keys(lines: Iterable[str], markers: Sequence[_MarkerDef]) -> Counter[tuple[str, str]]:
    counts: Counter[tuple[str, str]] = Counter()
    for line in lines:
        for label, pattern, _ in markers:
            for match in pattern.finditer(line):
                name = label or match.group(0)
                tail = " ".join(line[match.start():].split())
                counts[(name, tail)] += 1
    return counts


def _net_added_markers(
    section: _PatchSection, kinds: frozenset[str], markers: Sequence[_MarkerDef]
) -> list[str]:
    applicable = [m for m in markers if kinds & m[2]]
    if not applicable:
        return []
    net = _marker_keys(section.added, applicable) - _marker_keys(section.removed, applicable)
    grouped: Counter[str] = Counter()
    for (label, _), count in net.items():
        grouped[label] += count
    return [f"{label} x{count}" if count > 1 else label for label, count in sorted(grouped.items())]


def _detect_weakened_checks(facts: DiffFacts, strictness: str) -> list[BoundHit]:
    sections = _patch_sections(facts.patch)
    hits: list[BoundHit] = []

    for cf in facts.files:
        if cf.status == "D" and _is_test_path(cf.path):
            hits.append(BoundHit("weaken_checks", strictness, (cf.path,), f"deletes test file {cf.path}"))
            continue
        if cf.status == "R" and cf.old_path and _is_test_path(cf.old_path) and not _is_test_path(cf.path):
            hits.append(
                BoundHit(
                    "weaken_checks",
                    strictness,
                    cf.touched(),
                    f"moves test file {cf.old_path} to non-test location {cf.path}",
                )
            )

        if any(_is_dedicated_check_config(p) for p in cf.touched()):
            hits.append(
                BoundHit(
                    "weaken_checks",
                    strictness,
                    cf.touched(),
                    f"modifies check or CI configuration ({cf.describe()})",
                )
            )

        for reason in _shared_manifest_check_changes(cf, facts):
            hits.append(BoundHit("weaken_checks", strictness, (cf.path,), reason))

        kinds = _file_kinds(cf.path)
        if cf.binary and cf.status != "D" and (kinds & _SOURCE_SUFFIXES) and facts.read_head(cf.path) is None:
            hits.append(
                BoundHit(
                    "weaken_checks",
                    strictness,
                    (cf.path,),
                    f"introduces binary/NUL bytes into source file {cf.path}",
                )
            )

        section = sections.get(cf.path)
        if section is not None:
            skips = _net_added_markers(section, kinds, _SKIP_MARKERS)
            if skips:
                hits.append(
                    BoundHit(
                        "weaken_checks",
                        strictness,
                        (cf.path,),
                        f"adds test-skip markers in {cf.path}: {', '.join(skips)}",
                    )
                )
            supps = _net_added_markers(section, kinds, _SUPPRESSIONS)
            if supps:
                hits.append(
                    BoundHit(
                        "weaken_checks",
                        strictness,
                        (cf.path,),
                        f"adds lint/type/coverage suppressions in {cf.path}: {', '.join(supps)}",
                    )
                )

            if any(_FAIL_UNDER_MENTION_RE.search(ln) for ln in (*section.added, *section.removed)):
                bpath = cf.old_path if (cf.status == "R" and cf.old_path) else cf.path
                btext = facts.read_base(bpath) or ""
                htext = facts.read_head(cf.path) or ""
                bvals = sorted((float(m.group(1)) for m in _FAIL_UNDER_VALUE_RE.finditer(btext)), reverse=True)
                hvals = sorted((float(m.group(1)) for m in _FAIL_UNDER_VALUE_RE.finditer(htext)), reverse=True)
                if len(hvals) < len(bvals):
                    hits.append(
                        BoundHit(
                            "weaken_checks",
                            strictness,
                            (cf.path,),
                            f"removes a coverage fail_under threshold in {cf.path}",
                        )
                    )
                elif any(h < b for b, h in zip(bvals, hvals)):
                    hits.append(
                        BoundHit(
                            "weaken_checks",
                            strictness,
                            (cf.path,),
                            f"lowers coverage fail_under threshold in {cf.path} ({bvals} -> {hvals})",
                        )
                    )

    return hits


# ---------------------------------------------------------------------------
# Contract output comparison (contract_change)
# ---------------------------------------------------------------------------


def _normalize_contract_output(raw: str) -> list[str]:
    lines = [ln.rstrip() for ln in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[-1]:
        lines.pop()
    return lines


def check_contract_command(
    command: Sequence[str],
    parent_dir: str | Path,
    candidate_dir: str | Path,
    *,
    strictness: str = "ask_first",
    timeout_seconds: float = 120.0,
) -> BoundHit | None:
    """Run ``command`` (argv, no shell) in ``parent_dir`` and ``candidate_dir`` and diff stdout."""
    outputs: dict[str, list[str]] = {}
    env = {
        k: v
        for k, v in clean_git_env().items()
        if not any(s in k.upper() for s in ("SECRET", "PASSWORD", "CREDENTIAL"))
        and not k.upper().endswith(("API_KEY", "APIKEY", "TOKEN", "ACCESS_KEY", "PRIVATE_KEY"))
    }

    for label, cwd in (("parent", Path(parent_dir)), ("candidate", Path(candidate_dir))):
        try:
            proc = subprocess.run(
                list(command),
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return BoundHit(
                "contract_change",
                strictness,
                (),
                f"contract command timed out after {timeout_seconds}s on {label}; fails closed",
            )
        except OSError as exc:
            return BoundHit(
                "contract_change",
                strictness,
                (),
                f"contract command failed to launch on {label} ({exc}); fails closed",
            )
        if proc.returncode != 0:
            return BoundHit(
                "contract_change",
                strictness,
                (),
                f"contract command exited {proc.returncode} on {label}; fails closed",
            )
        outputs[label] = _normalize_contract_output(proc.stdout)

    if outputs["parent"] == outputs["candidate"]:
        return None

    diff_lines = list(
        difflib.unified_diff(outputs["parent"], outputs["candidate"], "parent", "candidate", lineterm="", n=1)
    )
    if len(diff_lines) > _DIFF_LINE_CAP:
        diff_lines = [*diff_lines[:_DIFF_LINE_CAP], f"... ({len(diff_lines) - _DIFF_LINE_CAP} more lines)"]
    return BoundHit(
        "contract_change",
        strictness,
        (),
        "public contract output changed:\n" + "\n".join(diff_lines),
    )


# ---------------------------------------------------------------------------
# Full 8-detector evaluation & report builder
# ---------------------------------------------------------------------------


def _hit_sort_key(hit: BoundHit) -> tuple[int, tuple[str, ...], str]:
    idx = BOUND_KINDS.index(hit.kind) if hit.kind in BOUND_KINDS else len(BOUND_KINDS)
    return (idx, hit.paths, hit.detail)


def check_bounds(facts: DiffFacts, spec: BoundsSpec) -> list[BoundHit]:
    """Run all applicable deterministic diff detectors on ``facts`` against ``spec``."""
    hits: list[BoundHit] = []

    # 1. protected_path (fixed: prohibit)
    for cf in facts.files:
        matched = [p for p in spec.protected if any(is_protected(t, (p,)) for t in cf.touched()) and not is_protected(p, (BRIEF_DIR,))]
        if matched:
            hits.append(
                BoundHit(
                    "protected_path",
                    "prohibit",
                    cf.touched(),
                    f"{cf.describe()}; protected: {', '.join(matched)}",
                )
            )
        non_brief_protected = [p for p in spec.protected if not is_protected(p, (BRIEF_DIR,))]
        hits.extend(
            _symlink_hits(
                cf,
                facts,
                non_brief_protected,
                kind="protected_path",
                strictness="prohibit",
                fail_on_escape=True,
            )
        )

    # 2. brief_edit (fixed: prohibit)
    for cf in facts.files:
        if any(is_protected(t, (BRIEF_DIR,)) for t in cf.touched()):
            hits.append(
                BoundHit(
                    "brief_edit",
                    "prohibit",
                    cf.touched(),
                    f"{cf.describe()} inside owner brief directory {BRIEF_DIR}",
                )
            )
        hits.extend(
            _symlink_hits(
                cf,
                facts,
                (BRIEF_DIR,),
                kind="brief_edit",
                strictness="prohibit",
                fail_on_escape=False,
            )
        )

    # 3. ask_first_path (fixed: ask_first)
    for cf in facts.files:
        if any(
            is_protected(t, spec.ask_first_paths)
            and not is_protected(t, spec.protected)
            and not is_protected(t, (BRIEF_DIR,))
            for t in cf.touched()
        ):
            hits.append(
                BoundHit(
                    "ask_first_path",
                    "ask_first",
                    cf.touched(),
                    f"{cf.describe()} touches ask-first path",
                )
            )

    # 4. outside_allowed_paths
    if spec.applies("outside_allowed_paths"):
        level = spec.level("outside_allowed_paths")
        for cf in facts.files:
            outside = [
                t
                for t in cf.touched()
                if not is_protected(t, spec.allowed_paths) and not is_protected(t, (BRIEF_DIR,))
            ]
            if outside:
                hits.append(
                    BoundHit(
                        "outside_allowed_paths",
                        level,
                        cf.touched(),
                        f"{cf.describe()} is outside allowed_paths ({', '.join(spec.allowed_paths)})",
                    )
                )

    # 5. size_cap
    if spec.applies("size_cap") and spec.max_changed_lines is not None:
        level = spec.level("size_cap")
        text_files = [cf for cf in facts.files if not cf.binary]
        binary_files = [cf.path for cf in facts.files if cf.binary]
        added = sum(cf.added for cf in text_files)
        removed = sum(cf.removed for cf in text_files)
        total = added + removed
        if total > spec.max_changed_lines:
            detail = f"{total} changed lines (+{added} -{removed}) exceed cap of {spec.max_changed_lines}"
            if binary_files:
                detail += f"; binary files not counted: {', '.join(binary_files)}"
            hits.append(
                BoundHit(
                    "size_cap",
                    level,
                    tuple(cf.path for cf in text_files),
                    detail,
                )
            )

    # 6. new_dependency
    if spec.applies("new_dependency"):
        hits.extend(_detect_new_dependencies(facts, spec.level("new_dependency")))

    # 7. weaken_checks
    if spec.applies("weaken_checks"):
        hits.extend(_detect_weakened_checks(facts, spec.level("weaken_checks")))

    return sorted(hits, key=_hit_sort_key)


def build_bounds_report(
    facts: DiffFacts, spec: BoundsSpec, contract_hit: BoundHit | None = None
) -> BoundsReport:
    """Evaluate ``facts`` against ``spec`` and return an immutable ``BoundsReport``."""
    if contract_hit is not None and contract_hit.kind != "contract_change":
        raise ValueError(f"contract_hit must have kind 'contract_change', got {contract_hit.kind!r}")
    hits = check_bounds(facts, spec)
    if contract_hit is not None and spec.applies("contract_change"):
        hits = sorted([*hits, contract_hit], key=_hit_sort_key)
    return BoundsReport(
        id="bndrep-" + uuid.uuid4().hex[:12],
        base_commit=facts.base_commit,
        head_commit=facts.head_commit,
        diff_digest=digest_text(facts.patch),
        spec_digest=spec.digest(),
        hits=tuple(hits),
        checked_kinds=tuple(k for k in BOUND_KINDS if spec.applies(k)),
    )
