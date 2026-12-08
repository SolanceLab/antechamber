# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""The old stdio entry (`python3 mcp_stdio.py`), kept so an install that still starts it keeps working.

Up to 1.5.0 this file ran a private engine for each app session. It no longer does: it is the connector
(connector.py), which forwards every MCP message to your one engine with this app's room key, or, when the app is not
connected yet, offers one tool that says to run `antechamber connect`. It never reads stores, opens an index or
starts a service of its own beyond the installed engine's. Standard library only."""
import sys

import connector


def main(**kw):
    connector.main(**kw)


if __name__ == "__main__":
    sys.exit(main())
