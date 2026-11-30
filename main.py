#!/usr/bin/env python3
"""mixxx-mcp-bridge MCP server entry point - stdio transport only.

Thin client of the long-lived MIDI bridge (python -m src.bridge, unit
mixxx-mcp-bridge.service). It never opens MIDI ports and prints nothing on
stdout, which belongs to the MCP protocol.

Usage: python main.py   (bridge socket: $MIXXX_MCP_BRIDGE_SOCKET, else
                         $XDG_RUNTIME_DIR/mixxx-mcp-bridge.sock, else
                         /run/user/<uid>/mixxx-mcp-bridge.sock;
                         music folder: $MIXXX_MCP_MUSIC_ROOT, default ~/Music)
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from src.server import mcp  # noqa: E402


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
