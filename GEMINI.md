# pqtools - Power Query M

This extension connects the `pqtools` MCP server. It runs, lints and formats
Power Query M - the language behind Power BI, Excel Get & Transform and
Microsoft Fabric dataflows - on this machine, with no Power BI or Excel. It
needs `uv` (for `uvx`) and Node.js 22 or newer on PATH.

When the user shares M, asks about an Advanced Editor query, or points at a
`.pq`, `.pbix`, `.pbit` or `.xlsx` file or a `.pbip` project, use the tools instead of predicting
what the query does:

- After writing or editing M: `pq_check`, then `pq_format`.
- To test a query: `pq_eval`. A query from Power BI usually reads a path on
  its author's machine; `bind` that step (usually `Source`) to a local file.
  Bind an ordinary CSV, header row and all.
- For a `.pbix`/`.xlsx`/`.pbip`: `pq_list_queries`, then `pq_show_query` or `pq_eval`
  with `member`. A query may use the file's other queries.
- In a Power BI project the M is in `.tmdl` text files. After editing one,
  `pq_check` that file.
- Unsure whether a function exists or is supported: `pq_explain`.

pqtools does not approximate. An unsupported construct is a typed error that
names it (`M_EVAL_UNSUPPORTED`): report that to the user, do not guess what
Power Query would have returned, and do not rewrite the query to avoid it.
No tool changes a file; edits come back as text.

The `power-query` skill in `skills/` has the M idioms models most often get
wrong and what each error code means.
