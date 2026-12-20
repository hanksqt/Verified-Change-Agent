"""The three MCP servers of Section 3.12. This file holds only the server table, so
`vca-lab secrets` can provision tokens without importing the MCP SDK."""

# Server name: (port, the one scope its tokens carry).
SERVERS = {
    "fabric-rw": (8201, "fabric:write"),
    "fabric-ro": (8202, "fabric:read"),
    "probe": (8203, "probe:run"),
}

# Which servers each client gets a token for (Section 3.14). Claude Code reads only (demo D10).
CLIENTS = {
    "change-agent": ("fabric-ro", "fabric-rw"),
    "verifier": ("fabric-ro", "probe"),
    "claude-code": ("fabric-ro",),
}
