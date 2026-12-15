# Worker navigation and optional MCP tools

The three navigation tools require workspace.read and run Python helpers inside the task sandbox. list_symbols takes a file path, find_symbol takes an exact name, and repo_map ranks by query terms. Restrict the path for large repositories. Use offset for additional pages. The map limits UTF-8 bytes as a conservative approximation to a token budget. Index scans cap files at 256, file bytes at 500000 and total read bytes at 12 MB. Inspect skipped reasons when the scan is incomplete. Definitions are cached by language suffix and content digest within one task.

Search uses a ripgrep candidate filter for compatible queries if rg is on the sandbox PATH. The Python matcher still controls line numbers, filtering, case and pagination. There is no host search dependency. Rebuild the optional docker/Dockerfile.aider image to install ripgrep. Use --build-arg WITH_TREE_SITTER=1 on that build to include JavaScript and TypeScript grammars. For other images, install the analysis extra inside the image. Without grammars, Python AST and plain text tools still work.

## MCP

Install the mcp extra on the host only when needed. The default is disabled. This release supports trusted local stdio servers. Each call opens a fresh official SDK session in a temporary working directory. It initializes the server, calls one explicitly bound tool once and closes the session. Long-running stateful browser sessions require a separate integration. Servers run as the host user, outside OpenSandbox. Only configure trusted executables. The registry controls invocation, not the OS permissions or network access of an external process.

Example for a trusted read-only reference lookup. Replace the placeholder path and supply the permissions in the task mandate and configuration ceiling before enabling. Keep other existing grants as appropriate.

```json
{
  "mcp_enabled": false,
  "mcp_servers": {
    "docs": {
      "enabled": false,
      "transport": "stdio",
      "command": "/absolute/path/to/trusted-server",
      "args": [],
      "timeout_seconds": 15,
      "env_names": [],
      "allowed_tools": ["lookup"],
      "tools": {
        "lookup": {
          "description": "Look up a local manual by title",
          "permissions": ["workspace.read"],
          "parameters": {"type":"object","properties":{"title":{"type":"string"}},"required":["title"]}
        }
      }
    }
  }
}
```

The registered name is mcp_docs_lookup. The task needs mcp.access plus every permission in the tool policy. Declare network.access for network-backed tools. Only trusted local descriptions and schemas enter the model context. Declare secret environment variable names via env_names, never put their values in the configuration, schema, description or arguments. Remote errors are normalized and tools are not automatically retried. Disable mcp_enabled to remove all MCP bindings. Optional dependencies can then be omitted.

Run the offline comparison with `python -B scripts/benchmark_worker_tools.py`. The comparison report documents the baseline and limitations.
