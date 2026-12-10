# Changelog

All notable changes to pqtools. Versions follow [semver](https://semver.org);
while the major version is 0, a minor release may change behaviour, and says so
here.

## 0.11.0 - 2026-12-10

The first release since 0.8.0 to reach PyPI. It contains all of 0.10.0 below,
which was tagged but never published, plus:

### Added

- **`pqtools-mcp`: an MCP server for AI agents.** Claude, Copilot, Cursor,
  Codex and any other Model Context Protocol client can now run, lint, format
  and rename Power Query M and read the queries inside `.pbix`/`.xlsx` files.
  Eight tools (`pq_eval`, `pq_check`, `pq_format`, `pq_rename`,
  `pq_list_queries`, `pq_show_query`, `pq_explain`, `pq_dependencies`), no
  Python dependencies (like the CLI, the tools that parse M need Node.js 22). **Read-only** (no tool writes a file) and **confined** (every
  path a tool or a query reads must be inside the `--root` directories;
  network and database access stay off unless the operator passes
  `--allow-net` / `--allow-db`). Start it with `uvx pqtools mcp`, `pq mcp`,
  `pqtools mcp` or `pqtools-mcp`.
- `IOPolicy(file_roots=...)`: confine `File.Contents`, `Folder.Files` and
  `Folder.Contents` to given directories, through `..` and symlinks. Empty -
  the default - keeps the previous behaviour. Refusals are `M_IO_BLOCKED`.
- A Claude Code plugin marketplace in the repository, with a `power-query`
  skill that teaches the M idioms models usually get wrong:
  `/plugin marketplace add GopalGB/pqtools`, then
  `/plugin install pqtools@pqtools`.
- `server.json` for the official MCP Registry (`io.github.GopalGB/pqtools`),
  and `.github/workflows/publish-mcp.yml`, which lists each release there once
  PyPI serves it (GitHub OIDC, no stored secret).
- A `pqtools` command (the same as `pq`) so `uvx pqtools ...` works without
  `--from`, and `python -m pqtools`.
- New failure code `M_MCP_ARGUMENTS`, with a `pq explain` entry.
- A project website in `docs/` for GitHub Pages, whose coverage figures,
  version, FAQ data and demo tables are checked against the code by
  `tests/test_landing_page.py`; a logo, a plugin icon and a social preview
  image.

### Fixed

- **A leading byte-order mark shifted every member split out of a section
  document by one character.** On any Power Query SDK connector - all of which
  start with a BOM - `pq list` named members that `pq show --member` and
  `pq eval --member` then rejected with a parse error.
- **A timed-out Node call left its pipe threads blocked on Linux** for as long
  as any process the child spawned stayed alive. The child now leads its own
  process group, and a timeout or Ctrl-C kills the group.
  The threads that kill wakes are now waited for before any pipe is closed,
  so a woken reader can no longer read a later call's output through a
  reused descriptor number.
- Two tests that failed only on GitHub's Linux runners (a fixture repository
  with no git identity; the thread leak above). They are what stopped the
  0.10.0 release job.

Found by the first CI run of the 0.10.0 code on Windows:

- **Windows has no `O_NOFOLLOW`, so the symlink refusals were off there.**
  `pq format --write` followed a symlinked lock file (and created whatever it
  pointed at), and read through a symlink swapped in between the check and the
  open. Where the flag is missing, the path is now checked before opening and
  again after: it must still be a plain entry, and the very file opened.
  Nothing changes where the flag exists.
- **Local-time conversion crashed on Windows outside 1970-3000.**
  `DateTimeZone.From(#time(6,15,0))` - documented to land on 1899-12-30 -
  `DateTime.FromFileTime(0)` and the other local-time functions raised a bare
  `OSError`, because Windows' C runtime cannot localise those years. They now
  read the host's own rule at the same date a whole number of 400-year cycles
  away, where the calendar, weekdays included, is identical. Other platforms
  are unchanged.
- CI's no-extras floor run never had a test runner (`pip install -e .` only),
  so it failed before printing anything; the release workflow had the same
  step. Both now install pytest into the floor venv and print the floor logs
  even when the step fails.
- `scripts/floor_digest.sh` needed Perl's `shasum`, which Git for Windows does
  not ship. It now falls back to `sha256sum`, normalised so the digest is the
  same whichever tool computed it.

Found by an independent review of this release before it was tagged:

- **One message could end an MCP session.** JSON nested deeper than the
  decoder recurses, or a lone UTF-16 surrogate in any reply - from a data file,
  `Character.FromNumber(55296)`, or an id echoed back - stopped the server
  with a traceback. Every message now gets a reply and the session goes on;
  a surrogate is sent as a `\ud800` escape. A client's reply is no longer
  answered, and a tool name that is not a string is `-32602`.
- **`File.Contents` under `--root` checked the path, then read it,** so a
  symlink swapped in between could lead out of the root. It now opens the file
  once and checks what the descriptor actually holds. It also refuses
  anything that is not a regular file, so a FIFO no longer hangs the server.
  A file a tool reads (`path`, `bind`) had the same gap through a directory
  swapped for a symlink, and is checked the same way.
- `Folder.Files` / `Folder.Contents` under `--root` listed a symlink leading
  out of the root with the outside file's size and dates; it is left out.
- Relative paths inside M resolve against the MCP server's first root, as
  relative tool arguments already did. The server's working directory is left
  alone, so a relative `MQUERY_NODE` still names the same Node.js.
- A request id of `NaN` or `Infinity` was echoed back as a bare `NaN`, which
  is not JSON, and one of `1e400` (valid JSON, but no float holds it) ran the
  tool and lost its id. Both are now parse errors. A float overflow under a builtin
  (`Number.Power(10.0, 100000)`) is a tool error, not an internal error.
- `pq_rename` on a container path with `[`, `*` or `?` in it looked for a file
  that does not exist (the path was glob-escaped for a verb that takes it
  as it is).
- A `.pbix`/`.xlsx` member is no longer read if it declares more than
  256 MiB decompressed (a 1.5 MB file drove `pq list` to 3 GB of memory).
- **The process-group kill could reach an unrelated process.** When a
  grandchild that had left the group still held a pipe, the runner reaped the
  child first and killed its group later, by which time the pid could have
  been reused. The child is now reaped last, so its pid stays reserved.
  Ctrl-C while a grandchild held a pipe also hung until that grandchild
  exited; it now returns at once.
- Docs and the agent skill claimed more than is true: `pq list` / `pq show`
  on a `.pbip` (they do not see its queries yet), "exact Power Query
  semantics", "pure Python" (Node.js 22 runs the parser), and a stale "never
  runs a connector". All corrected.

## 0.10.0 - tagged 2026-09-15, never published

The release job failed on the two Linux-only test failures fixed in 0.11.0, so
this version never reached PyPI. Everything in it ships in 0.11.0.

- **Connectors behind a default-deny gate.** `Web.Contents`, `OData.Feed`,
  `Folder.*`, `Excel.Workbook`, `Sql.Database`, `PostgreSQL.Database`,
  `MySQL.Database`, `Oracle.Database` and `Odbc.*` run, off until
  `--allow-net` / `--allow-db`; private and link-local addresses stay blocked
  even then.
- **The M standard library: 640 builtins** (from 299), each name checked
  against Microsoft's reference, each arity and nullability against its own
  reference page, and Microsoft's worked examples run as a test gate.
- **The M operators per the specification's operand tables** - `null`
  propagation, date and duration arithmetic, `&` on records and lists.
- **New commands:** `pq show`, `pq explain` (what a function or code means),
  `pq diff`, globs on every read-only verb, `--set-param`, and
  `--to parquet`.
- **Export:** `to_pandas()`, `to_arrow()`, `to_parquet()`.
- `pq check` says what each diagnostic means and how to fix it.
- M character escapes (`#(lf)`), record-key item access
  (`Source{[Item="Colors",Kind="Sheet"]}`), and `--bind` of `.xlsx` files - the
  three things that broke most real Power Query-generated M.

## 0.8.0 - 2026-09-04

- The full container loop: `pq list`, `pq add`, write-back into `.xlsx` /
  `.pbix` with a `.bak`, and `#table`.

## 0.7.0 - 2026-09-04

- Read, check and run the queries inside `.pbix`, `.pbit`, `.xlsx` and
  `.pbip`; quoted identifiers fixed.

## 0.6.0 - 2026-09-04

- Local-file sources run natively: `Csv.Document(File.Contents(...))` needs no
  `--bind`.

## 0.5.0 - 2026-09-04

- 270 M builtins, all six `JoinKind` values, enum values, and a README whose
  builtin list is checked by a test.

## 0.4.0 - 2026-09-03

- `pq eval`: run a query's transformation chain locally on your own data.
- The first `pqtools` release on PyPI. It also carried the unpublished 0.2.0
  (renamed from `mquery-toolkit`, command `pq`) and 0.3.0 (read Power Query
  out of `.pbix`, `.pbit` and `.xlsx` without Power BI).

## 0.1.0 - 2026-09-03

- The linter, formatter and safe rename, published as `mquery-toolkit` and
  yanked the same day for a command-name collision.
