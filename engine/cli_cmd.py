# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Builds every runnable `antechamber` command shown to a person. Standard library only.

`antechamber` is not on PyPI, so every command printed or copied for a person to run uses the pinned GitHub source
for the installed package version: `uvx --from git+https://github.com/SolanceLab/antechamber@v<VERSION> antechamber ...`."""
import importlib.metadata
import os
import shlex
import tomllib

PACKAGE = "antechamber"
REPO = "git+https://github.com/SolanceLab/antechamber"


def package_version():
    """The installed package version (from package metadata when installed; pyproject.toml from a checkout)."""
    try:
        v = importlib.metadata.version(PACKAGE).strip()
        if v:
            return v
    except importlib.metadata.PackageNotFoundError:
        pass
    pyproject = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "pyproject.toml")
    with open(pyproject, "rb") as f:
        proj = tomllib.load(f).get("project") or {}
    v = proj.get("version")
    if proj.get("name") == PACKAGE and isinstance(v, str) and v.strip():
        return v.strip()
    raise RuntimeError(f"{PACKAGE} package version not found")


def run_command(args):
    """Build `uvx --from git+https://github.com/SolanceLab/antechamber@v<VERSION> antechamber <args>`.
    `args` may be a sequence of arguments (each quoted with shlex.quote) or a pre-formatted string."""
    tail = args.strip() if isinstance(args, str) else shlex.join(str(a) for a in args)
    head = f"uvx --from {REPO}@v{package_version()} {PACKAGE}"
    return f"{head} {tail}" if tail else head
