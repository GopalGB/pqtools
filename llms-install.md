# Installing the pqtools MCP server

For an AI assistant setting pqtools up on a user's machine. pqtools runs,
lints and formats Power Query M locally. The server is read-only and speaks
MCP over stdio.

## Requirements

- Node.js 22 or newer on PATH (`node --version`). pqtools runs Microsoft's
  own M parser with it.
- Either `uv` (`uvx --version`) or Python 3.11+ with `pip`.

No API key, account or environment variable is needed.

## Server configuration

With uv - nothing to install first:

```json
{
  "mcpServers": {
    "pqtools": {
      "command": "uvx",
      "args": ["pqtools", "mcp", "--root", "/absolute/path/to/the/users/queries"]
    }
  }
}
```

Without uv: run `pip install pqtools`, then use `"command": "pqtools-mcp"`
with `"args": ["--root", "/absolute/path/to/the/users/queries"]`.

`--root` is the folder the tools and the queries they run may read. Ask the
user which folder holds their `.pq`, `.pbix` or `.xlsx` files; it defaults to
the directory the server starts in, which for most clients is not the user's
project. It can be given more than once. Do not add `--allow-net` or
`--allow-db` unless the user asks for queries to reach the network or a
database.

## Check that it works

Call `pq_eval` with `{"source": "1 + 1"}`. The reply is `{"result": 2}`.

If the reply is a `NODE_ERROR`, Node.js is missing or older than 22. If the
client reports that `pqtools` has no executable named `pqtools`, an old
release is cached: run `uvx --refresh pqtools mcp --help` once.
