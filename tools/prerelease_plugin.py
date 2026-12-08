# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Write a pre-release copy of the plugin whose commands run this checkout, not the released tag.

The plugin files pin the released package (`uvx --from git+https://github.com/SolanceLab/antechamber@vX.Y.Z`). Until
a new tag exists, installing them runs the old release. This builds the source you choose (default: this checkout's
folder) ONCE, into its own environment inside OUT_DIR, and writes a local marketplace holding a copy of `plugin/`
whose server and hook commands run that build directly. Nothing is installed or resolved when a hook or the server
starts, so the recall hook's 3 seconds cover only its call. The version stays as it is. To pick up later source
edits, generate again into a new folder. OUT_DIR must be new or empty (nothing here deletes anything).

    python3 tools/prerelease_plugin.py OUT_DIR [--source PATH_OR_URL] [--offline] [--find-links DIR]
    claude plugin marketplace add OUT_DIR && claude plugin install antechamber@antechamber-prerelease
    codex plugin marketplace add OUT_DIR && codex plugin add antechamber@antechamber-prerelease
    agy plugin install OUT_DIR/plugin

--offline (needs uv and a source folder) takes dependencies only from uv's cache, never the network.
--find-links DIR takes every build and runtime dependency from the wheels in DIR and never asks a package index.
These two modes keep the build away from package indexes; they are a convenience for tests, not a network sandbox
(a dependency the source itself pins to a URL is still fetched). This tool is for trying a pre-release; it never ships.
Remove it after testing with `claude plugin marketplace remove antechamber-prerelease` (or the codex equivalent)."""
import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BUILD_SECONDS = 600
PIN = re.compile(r"git\+https://github\.com/SolanceLab/antechamber@v\d+\.\d+\.\d+")
NAME = "antechamber-prerelease"
HOOK = re.compile(r"(?:command -v uvx >/dev/null 2>&1 && )?uvx --from " + PIN.pattern + r" (antechamber[-\w]*)")


def build(env_dir, source, offline=False, find_links=None):
    """Builds `source` once into a new environment at `env_dir`; returns its bin folder. The package itself is always
    rebuilt from the source as it is now (never a cached build of it). With `find_links`, every dependency (the build
    backend included) comes from that folder of wheels and no package index is asked."""
    clean = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if offline or find_links:
        if "://" in source or not os.path.isdir(source):
            raise SystemExit("--offline and --find-links need a source folder, not a URL; nothing was built.")
        if find_links and not os.path.isdir(find_links):
            raise SystemExit("--find-links needs a folder of wheels; nothing was built.")
        if not shutil.which("uv"):
            raise SystemExit("--offline and --find-links need uv; nothing was built.")
        # pip and uv settings from the environment could add a remote index or link: none in these modes
        clean = {k: v for k, v in clean.items() if not k.startswith(("PIP_", "UV_INDEX", "UV_EXTRA_INDEX",
                                                                      "UV_FIND_LINKS", "UV_DEFAULT_INDEX",
                                                                      "UV_CONFIG_FILE"))}
        clean["PIP_CONFIG_FILE"] = os.devnull
        clean["UV_NO_CONFIG"] = "1"
    py = os.path.join(env_dir, "bin", "python")
    local = ["--no-index", "--find-links", find_links] if find_links else []
    if shutil.which("uv") and os.path.isdir(source):     # a folder: a new wheel file, so no earlier build is reused
        no_net = ["--offline"] if offline or find_links else []
        flags = no_net + local
        wheels = os.path.join(os.path.dirname(env_dir), "wheel")
        steps = [["uv", "venv", *no_net, env_dir],
                 ["uv", "build", *flags, "--wheel", "--out-dir", wheels, source],
                 lambda: ["uv", "pip", "install", *flags, "--python", py,
                          *[os.path.join(wheels, w) for w in os.listdir(wheels) if w.endswith(".whl")]]]
    elif shutil.which("uv") and not offline and not find_links:
        steps = [["uv", "venv", env_dir],
                 ["uv", "pip", "install", "--refresh-package", "antechamber", "--python", py, source]]
    elif offline and not find_links:
        raise SystemExit("--offline needs uv and a source folder; nothing was built.")
    else:
        steps = [[sys.executable, "-m", "venv", env_dir],
                 [py, "-m", "pip", "install", "--no-cache-dir", *local, source]]
    for cmd in steps:
        cmd = cmd() if callable(cmd) else cmd
        p = subprocess.run(cmd, env=clean, capture_output=True, text=True, timeout=BUILD_SECONDS)
        if p.returncode:
            raise SystemExit(f"building {source} failed: {(p.stderr or p.stdout)[-500:]}")
    bin_dir = os.path.join(env_dir, "bin")
    for exe in ("antechamber-mcp", "antechamber-hook"):
        if not os.path.isfile(os.path.join(bin_dir, exe)):
            raise SystemExit(f"the build made no {exe} command")
    return bin_dir


def _repin(obj, bin_dir):
    """`obj` with every `uvx --from <release pin> <command>` replaced by the built command in `bin_dir`."""
    if isinstance(obj, dict):
        out = {k: _repin(v, bin_dir) for k, v in obj.items()}
        args = out.get("args")
        if out.get("command") == "uvx" and isinstance(args, list) and len(args) >= 3 and args[0] == "--from" \
                and isinstance(args[1], str) and PIN.fullmatch(args[1]):
            out["command"], out["args"] = os.path.join(bin_dir, args[2]), args[3:]
        return out
    if isinstance(obj, list):
        return [_repin(v, bin_dir) for v in obj]
    if isinstance(obj, str):
        return HOOK.sub(lambda m: shlex.quote(os.path.join(bin_dir, m.group(1))), obj)
    return obj


def write(out, source=ROOT, offline=False, find_links=None):
    """Builds `source` and writes the pre-release marketplace into `out`, which must be missing or empty; returns the
    plugin folder. Nothing is ever deleted: a folder holding anything is refused."""
    if os.path.exists(out) and (not os.path.isdir(out) or os.listdir(out)):
        raise SystemExit(f"{out} is not empty. Pick a new or empty folder; nothing was changed.")
    bin_dir = build(os.path.join(out, "env"), source, offline, find_links)
    plugin = os.path.join(out, "plugin")
    shutil.copytree(os.path.join(ROOT, "plugin"), plugin, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for d, _, files in os.walk(plugin):
        for name in files:
            if name.endswith(".json"):
                path = os.path.join(d, name)
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(_repin(data, bin_dir), f, indent=2)
                    f.write("\n")
    for rel in ((".claude-plugin", "marketplace.json"), (".agents", "plugins", "marketplace.json")):
        with open(os.path.join(ROOT, *rel), encoding="utf-8") as f:
            market = json.load(f)
        market["name"] = NAME
        os.makedirs(os.path.join(out, *rel[:-1]), exist_ok=True)
        with open(os.path.join(out, *rel), "w", encoding="utf-8") as f:
            json.dump(market, f, indent=2)
            f.write("\n")
    return plugin


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", help="a new or empty folder")
    ap.add_argument("--source", default=ROOT, help="what to build (default: this checkout)")
    ap.add_argument("--offline", action="store_true", help="dependencies from uv's cache only (needs uv)")
    ap.add_argument("--find-links", help="a folder of wheels that supplies every dependency; no package index is asked")
    a = ap.parse_args(argv)
    src = a.source if "://" in a.source else os.path.abspath(a.source)
    write(os.path.abspath(a.out), src, a.offline, a.find_links and os.path.abspath(a.find_links))
    print(f"pre-release plugin written to {os.path.abspath(a.out)}; its commands run a build of {src}")


if __name__ == "__main__":
    sys.exit(main())
