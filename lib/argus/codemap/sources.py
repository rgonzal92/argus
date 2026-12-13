"""Source repository detection shared by discovery and the read-only setup preview."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path

SPEC_SUFFIXES = (".spec.ts", ".test.ts")
SKIP_DIRS = {"node_modules", "bin", "obj", "dist", "build", ".git", ".nx", "coverage", ".next", "out"}


def git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def regular(root: Path, rel: str) -> bool:
    """A regular file, or a link to one inside the repo. Dangling and escaping links are skipped."""
    real = os.path.realpath(root / rel)
    return real.startswith(os.path.realpath(root) + os.sep) and os.path.isfile(real)  # a root may be a link


def listed(root: Path, *paths: str) -> set[str] | None:
    """Those of `paths` that git tracks or would track (not ignored); None outside git."""
    out = git(root, "--literal-pathspecs", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *paths)
    return None if out is None else set(out.split("\0"))


def files_in(root: Path, wanted: Callable[[str], bool]) -> set[str]:
    """Every file to index: what git tracks or would track, or the whole tree outside git."""
    paths = listed(root, ".")
    if paths is None:
        paths = set()
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
            paths |= {os.path.relpath(os.path.join(d, f), root) for f in files}
    return {p for p in paths if wanted(p) and regular(root, p)}


ROLES = (  # on a tie the earlier role wins: a front end with as many unit specs as components is a front end
    ("frontend", lambda p: p.endswith(".tsx")),
    ("backend", lambda p: p.endswith(".cs")),
    ("tests", lambda p: p.endswith(SPEC_SUFFIXES)),
)


def repos(workspace: Path) -> list[dict[str, str]]:
    """The source folders of the workspace with their roles, or the git repos next to it when it holds none."""
    out: list[dict[str, str]] = []
    for base in (workspace, workspace.parent):
        for root in sorted(
            p
            for p in base.iterdir()
            if p.name not in SKIP_DIRS and p.is_dir() and p != workspace and not p.name.startswith(".")
        ):
            files = (
                files_in(
                    root,
                    lambda p: p.endswith((".tsx", ".cs", *SPEC_SUFFIXES)) and SKIP_DIRS.isdisjoint(p.split("/")[:-1]),
                )
                if base == workspace or (root / ".git").exists()
                else ()
            )
            counts = {role: sum(map(test, files)) for role, test in ROLES}
            if any(counts.values()):
                role = max(counts, key=lambda r: counts[r])
                out.append({"id": root.name, "root": os.path.relpath(root, workspace), "role": role})
        if out:
            break
    return out


def nested_roots(roots: dict[str, Path]) -> dict[str, dict[str, str]]:
    """Child prefixes in each repo, deepest first. Roots must already be resolved."""
    if len(set(roots.values())) != len(roots):
        raise ValueError("Two source ids refer to the same folder. Select it only once.")
    ordered = sorted(roots, key=lambda key: len(roots[key].parts), reverse=True)
    return {
        repo: {str(roots[k].relative_to(root)) + "/": k for k in ordered if root in roots[k].parents}
        for repo, root in roots.items()
    }


def ownership_notes(nested: dict[str, dict[str, str]]) -> list[str]:
    return [
        f"Deepest source owns each file. Use {child}:file.js for {parent}:{prefix}file.js."
        for parent, children in nested.items()
        for prefix, child in children.items()
    ]
