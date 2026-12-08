# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Launcher for `antechamber-mcp` (the connector into the one engine), `antechamber-hook` and `antechamber`."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def engine_dir():
    """The bundled engine (installed: _engine next to this file; from a checkout: the repo's engine folder)."""
    for d in (os.path.join(HERE, "_engine"), os.path.join(os.path.dirname(HERE), "engine")):
        if os.path.isfile(os.path.join(d, "connector.py")):
            return d
    raise SystemExit("antechamber: the bundled engine is missing")


def usage():
    try:                     # the pinned command comes from the bundled engine; help still prints without it
        d = engine_dir()
        if d not in sys.path:
            sys.path.insert(0, d)
        import cli_cmd
        cmd = cli_cmd.run_command(["connect", "claude-code"])
    except (SystemExit, Exception):
        cmd = "antechamber connect claude-code"
    return (
        "usage: antechamber-mcp [--route scriptorium] [--help] [--where]\n\n"
        "Antechamber's connector: the app starts it, it speaks MCP on stdin and stdout and forwards every message to your one\n"
        "Antechamber engine, with this app's room key from the keychain. It never runs an engine of its own.\n"
        f"Connect this app once first, in a terminal: {cmd} (or codex, antigravity).\n"
        "  --route NAME  forward to an add-on route instead of /mcp (for example scriptorium)\n"
        "  --where   print the bundled engine folder\n"
        "  -h, --help  show this text"
    )


def default_config(home=None):
    """Plugin settings file (the engine's stdio_env owns the rule)."""
    sys.path.insert(0, engine_dir())
    import stdio_env
    return stdio_env.default_config(home)


def main():
    args = sys.argv[1:]
    if "--help" in args or "-h" in args:
        print(usage())
        return
    d = engine_dir()
    if "--where" in args:
        print(d)
        return
    sys.path.insert(0, d)
    import connector
    connector.main(argv=args)


def hook():
    """`antechamber-hook claim|recall`: the plugin's SessionStart and UserPromptSubmit hooks (engine/connector.py)."""
    sys.path.insert(0, engine_dir())
    import connector
    sys.exit(connector.hook())


def cli():
    """`antechamber`: connect, disconnect, uninstall and engine code (engine/connect.py)."""
    d = engine_dir()
    os.environ.setdefault("ANTECHAMBER_CONFIG", os.path.join(os.path.expanduser("~"), ".config", "antechamber", "engine.toml"))
    sys.path.insert(0, d)
    import connect
    sys.exit(connect.main())
