"""``pqtools-mcp`` - pqtools as a Model Context Protocol server.

This is how an AI agent (Claude, Cursor, VS Code Copilot, Codex, any MCP
client) gets Power Query M as a tool: lint it, format it, run it against a
local CSV, and look inside .pbix/.xlsx files, instead of guessing.

Zero dependencies, like the rest of the package. MCP over stdio is
newline-delimited JSON-RPC 2.0, and the part of it a tools-only server needs
is small enough to state here in full: ``initialize``, ``ping``,
``tools/list`` and ``tools/call``. Speaking the handshake revisions
(2024-11-05 through 2025-11-25) covers every client generation: a client on
the stateless 2026-07-28 revision probes ``server/discover`` first and, on
the "method not found" this server answers, falls back to the handshake by
design.

Two properties are the point of this module, not details of it:

- **Read-only.** No tool writes, renames, or deletes anything. Edits come
  back as text for the agent (or its human) to apply, so a confused or
  prompt-injected model can at worst read what it was allowed to read.
- **Confined.** The model writes the M it evaluates, and M can read files
  (``File.Contents``, ``Folder.Files``). Every path - a tool argument, a
  ``bind`` file, or a path inside the query - must resolve inside the
  ``--root`` directories (default: the working directory). Network and
  database connectors stay off unless the human starting the server passes
  ``--allow-net`` / ``--allow-db``; no tool argument can turn them on.

Each tool is a thin call into the same functions the ``pq`` CLI runs, so a
tool and the matching command cannot disagree.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import io
import json
import math
import os
import re
import sys
from collections.abc import Callable, Mapping
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import IO, Any

from . import cli, core
from .builtins._shared import EmptyTable
from .core import (
    MQueryError,
    check,
    dependencies,
    diagnostic_help,
    format_source,
    rename,
)
from .evaluate import evaluate
from .io import IOPolicy

# Oldest to newest. A client asking for one of these gets it back; anything
# else gets the newest, and the client decides whether it can speak that.
PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LATEST_PROTOCOL_VERSION = PROTOCOL_VERSIONS[-1]

# JSON-RPC 2.0 error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

DEFAULT_MAX_ROWS = 100
MAX_MAX_ROWS = 10_000
# A tool result lands in a model's context window. Past this, a result is
# cut and says so - a silently shortened answer is the one thing this
# package refuses to give.
MAX_RESULT_CHARS = 200_000


def _version() -> str:
    try:
        return version("pqtools")
    except PackageNotFoundError:  # pragma: no cover - a bare checkout
        return "0+unknown"


class ArgumentError(MQueryError):
    """A tool was called with arguments it cannot use.

    Reported to the model as a tool result with ``isError``, not as a
    protocol error - MCP 2025-11-25 asks for exactly that, so the model reads
    the message and corrects its own call.
    """

    code = "M_MCP_ARGUMENTS"


class ToolError(Exception):
    """A `pq` command run on a tool's behalf failed with its own code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _schema(
    properties: dict[str, Any], required: list[str] | None = None
) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = required
    return schema


_SOURCE = {
    "type": "string",
    "description": "Power Query M source text - a `let ... in ...` query, an "
    "expression, or a `section` document. Pass this OR `path`, not both.",
}
_PATH = {
    "type": "string",
    "description": "Path to a .pq / .m / .pqm file, a .pbix / .pbit / .xlsx "
    "container, or a Power BI project: its .pbip, or one .tmdl file of its "
    "model. Relative paths resolve against the first allowed "
    "root. Pass this OR `source`, not both.",
}
_MEMBER = {
    "type": "string",
    "description": "Name of one query inside a .pbix/.xlsx or section document "
    "(see pq_list_queries). It may use the file's other queries - parameters, "
    "functions, staging queries - and they run only if it does.",
}


class Server:
    """One MCP session over a pair of byte streams."""

    def __init__(self, policy: IOPolicy) -> None:
        if not policy.file_roots:
            raise ValueError("the MCP server needs at least one file root")
        self.policy = policy
        self.base = Path(policy.file_roots[0])
        self.version = _version()
        open_world = policy.allow_net or policy.allow_db
        self.tools: dict[str, tuple[dict[str, Any], Callable[[dict[str, Any]], Any]]]
        self.tools = {
            "pq_eval": (
                {
                    "title": "Run a Power Query M query",
                    "description": (
                        "Evaluate a Power Query M query locally and return its "
                        "result as JSON (a table is a list of row objects). Runs "
                        "the whole transformation chain - Table.*, List.*, "
                        "Text.*, joins, Table.Group, pivots, types, dates - "
                        "with exact Power Query semantics, plus local "
                        "Csv.Document/File.Contents sources. A query copied from "
                        "Power BI usually reads a path from the author's machine "
                        "(C:\\Users\\...): use `bind` to substitute a local "
                        "CSV/JSON file for that step. Anything pqtools cannot "
                        "run exactly fails with a typed error naming the "
                        "construct (M_EVAL_UNSUPPORTED) - it never approximates. "
                        "A failure names the `step` it was in (and the "
                        "`query`, if that was another one)."
                    ),
                    "inputSchema": _schema(
                        {
                            "source": _SOURCE,
                            "path": _PATH,
                            "member": _MEMBER,
                            "bind": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Give a step a local data file, "
                                'e.g. {"Source": "sales.csv"}. A step written '
                                "Csv.Document(...) keeps its own options and "
                                "reads this file instead of its source, so an "
                                "ordinary CSV with a header row works with the "
                                "query's own Table.PromoteHeaders. Any other "
                                "step is replaced whole and never run: a .csv "
                                "becomes a table named by its header row (all "
                                "text), a .json its content, an .xlsx the "
                                "Excel.Workbook navigation table. With `member`, "
                                'a name is a step of that query; "Other!Step" '
                                "is a step of another query, and a query's own "
                                "name replaces that whole query.",
                            },
                            "params": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                                "description": "Set a step, or a parameter "
                                "query of the file, to an M expression, e.g. "
                                '{"StartDate": "#date(2024, 1, 1)", "Region": '
                                '"\\"West\\""}.',
                            },
                            "max_rows": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": MAX_MAX_ROWS,
                                "default": DEFAULT_MAX_ROWS,
                                "description": "Return at most this many rows "
                                "of a list/table result; the total is always "
                                "reported.",
                            },
                        }
                    ),
                    "annotations": _annotations(open_world=open_world),
                },
                self._eval,
            ),
            "pq_check": (
                {
                    "title": "Lint Power Query M",
                    "description": (
                        "Lint Power Query M with Microsoft's own parser: syntax "
                        "errors, duplicate or unused steps, unresolved "
                        "references, hard-coded credentials, dynamic "
                        "Web.Contents URLs. Each diagnostic carries a line, "
                        "column, severity and a suggested fix. Run this on any "
                        "M you write or edit before showing it to the user. "
                        "Accepts .pbix/.xlsx files and checks every query "
                        "inside."
                    ),
                    "inputSchema": _schema({"source": _SOURCE, "path": _PATH}),
                    "annotations": _annotations(),
                },
                self._check,
            ),
            "pq_format": (
                {
                    "title": "Format Power Query M",
                    "description": (
                        "Format Power Query M with Microsoft's official "
                        "powerquery-formatter and return the formatted text. "
                        "Nothing is written to disk. For a .pbix/.xlsx, returns "
                        "the would-be result for the queries inside."
                    ),
                    "inputSchema": _schema({"source": _SOURCE, "path": _PATH}),
                    "annotations": _annotations(),
                },
                self._format,
            ),
            "pq_rename": (
                {
                    "title": "Rename a step in a Power Query M query",
                    "description": (
                        "Rename one top-level `let` step everywhere it is "
                        "referenced - a scope-aware rename, so text inside "
                        "string literals or comments is never touched. Returns "
                        "the new source; nothing is written to disk."
                    ),
                    "inputSchema": _schema(
                        {
                            "source": _SOURCE,
                            "path": _PATH,
                            "old": {"type": "string", "description": "Step name now."},
                            "new": {"type": "string", "description": "New step name."},
                        },
                        ["old", "new"],
                    ),
                    "annotations": _annotations(),
                },
                self._rename,
            ),
            "pq_list_queries": (
                {
                    "title": "List the queries in a Power BI or Excel file",
                    "description": (
                        "List every Power Query query stored in a .pbix, .pbit "
                        "or .xlsx file (or a section document) without opening "
                        "Power BI or Excel. Each name works as `member` for "
                        "pq_show_query and pq_eval. A .pbip project works "
                        "too: its tables' M partitions and its named "
                        "expressions are read from the TMDL files."
                    ),
                    "inputSchema": _schema({"path": _PATH}, ["path"]),
                    "annotations": _annotations(),
                },
                self._list,
            ),
            "pq_show_query": (
                {
                    "title": "Show a query's M source",
                    "description": (
                        "Return the M source of one query inside a .pbix/.pbit/"
                        ".xlsx file or section document. Never runs it."
                    ),
                    "inputSchema": _schema(
                        {"path": _PATH, "member": _MEMBER}, ["path"]
                    ),
                    "annotations": _annotations(),
                },
                self._show,
            ),
            "pq_explain": (
                {
                    "title": "Explain a Power Query function or diagnostic code",
                    "description": (
                        "Say whether pqtools implements a Power Query M function "
                        "(e.g. Table.Group, Sql.Database) and, if not, why; or "
                        "explain a diagnostic/error code (e.g. M004, "
                        "M_EVAL_UNSUPPORTED) and how to fix it."
                    ),
                    "inputSchema": _schema(
                        {
                            "name": {
                                "type": "string",
                                "description": "A function name such as "
                                "Table.Pivot, or a code such as M003.",
                            }
                        },
                        ["name"],
                    ),
                    "annotations": _annotations(),
                },
                self._explain,
            ),
            "pq_dependencies": (
                {
                    "title": "List the functions a query calls",
                    "description": (
                        "List every function a Power Query M query calls - a "
                        "quick inventory of which connectors (Sql.Database, "
                        "Web.Contents, ...) and transformations it depends on."
                    ),
                    "inputSchema": _schema({"source": _SOURCE, "path": _PATH}),
                    "annotations": _annotations(),
                },
                self._dependencies,
            ),
        }

    # ------------------------------------------------------------------ wire

    def serve(self, reader: IO[bytes], writer: IO[bytes]) -> None:
        """Answer messages from `reader` until it closes.

        No single message may end the session: whatever one line does - JSON
        nested deeper than the decoder recurses, a reply that will not
        serialise, a bug in a tool - it gets an error reply and the next line
        is read as usual.
        """
        for raw in iter(reader.readline, b""):
            line = raw.strip()
            if not line:
                continue
            try:
                reply = self._reply_to(line)
            except Exception as error:  # pragma: no cover - a bug in this module
                reply = _error(None, INTERNAL_ERROR, type(error).__name__)
            if reply is not None:
                self._send_safely(writer, reply)

    def _reply_to(self, line: bytes) -> Any:
        try:
            message = json.loads(line, parse_constant=_no_constant, parse_float=_finite)
        except (ValueError, RecursionError):
            # RecursionError: `[[[[...` deeper than the decoder recurses is
            # malformed input, not a reason to stop serving.
            return _error(None, PARSE_ERROR, "Parse error")
        if isinstance(message, list):
            # JSON-RPC batches were part of 2025-03-26 only; answering one
            # costs nothing and keeps that revision whole.
            if not message:
                return _error(None, INVALID_REQUEST, "Empty batch")
            replies = [r for r in map(self.handle, message) if r is not None]
            return replies or None
        return self.handle(message)

    def _send_safely(self, writer: IO[bytes], reply: Any) -> None:
        try:
            self._send(writer, reply)
        except (ValueError, TypeError, RecursionError) as error:
            # Nothing was written: `_send` encodes the whole message first.
            message = f"the reply could not be encoded ({type(error).__name__})"
            request_id = reply.get("id") if isinstance(reply, dict) else None
            try:
                self._send(writer, _error(request_id, INTERNAL_ERROR, message))
            except (ValueError, TypeError, RecursionError):
                # The id itself was the part that would not encode.
                self._send(writer, _error(None, INTERNAL_ERROR, message))

    @staticmethod
    def _send(writer: IO[bytes], payload: Any) -> None:
        # `json.dumps` escapes every newline inside a string, so one message
        # is always exactly one line, which is the whole stdio framing rule.
        try:
            data = json.dumps(
                payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")
        except UnicodeEncodeError:
            # A lone surrogate - from a data file, `Character.FromNumber(55296)`
            # or a request echoed back - has no UTF-8 form, and the error
            # escaped the loop and ended the session. ASCII JSON writes it as
            # a \ud800 escape, which is valid JSON and loses nothing.
            data = json.dumps(
                payload, ensure_ascii=True, allow_nan=False, separators=(",", ":")
            ).encode("ascii")
        writer.write(data + b"\n")
        writer.flush()

    def handle(self, message: Any) -> dict[str, Any] | None:
        """One JSON-RPC message in, at most one reply out."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            request_id = message.get("id") if isinstance(message, dict) else None
            return _error(request_id, INVALID_REQUEST, "Invalid Request")
        method = message.get("method")
        if "id" not in message or (
            "method" not in message and ("result" in message or "error" in message)
        ):
            # A notification (`notifications/initialized`, `.../cancelled`)
            # or a client's reply (to a request this server never sends).
            # Neither is ever answered.
            return None
        request_id = message["id"]
        if not isinstance(method, str):
            return _error(request_id, INVALID_REQUEST, "Invalid Request")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return _error(request_id, INVALID_PARAMS, "params must be an object")
        try:
            if method == "initialize":
                return _result(request_id, self._initialize(params))
            if method == "ping":
                return _result(request_id, {})
            if method == "tools/list":
                return _result(request_id, {"tools": self.tool_list()})
            if method == "tools/call":
                return self._call(request_id, params)
            # Not advertised in the capabilities, but some clients ask anyway;
            # an empty answer is truer than an error that reads as a fault.
            if method == "resources/list":
                return _result(request_id, {"resources": []})
            if method == "resources/templates/list":
                return _result(request_id, {"resourceTemplates": []})
            if method == "prompts/list":
                return _result(request_id, {"prompts": []})
            return _error(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")
        except Exception as error:  # pragma: no cover - a bug in this module
            return _error(
                request_id, INTERNAL_ERROR, f"{type(error).__name__}: {error}"
            )

    def _initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        version = (
            requested if requested in PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {
                "name": "pqtools",
                "title": "pqtools - Power Query M",
                "version": self.version,
            },
            "instructions": self.instructions(),
        }

    def instructions(self) -> str:
        roots = ", ".join(self.policy.file_roots)
        net = "on" if self.policy.allow_net else "off"
        db = "on" if self.policy.allow_db else "off"
        return (
            "pqtools runs, lints and formats Power Query M - the language behind "
            "Power BI, Excel Get & Transform and Microsoft Fabric dataflows - "
            "locally, with no Power BI or Excel.\n"
            "- After writing or editing M, call pq_check and pq_format before "
            "presenting it.\n"
            "- To test a query, call pq_eval. Queries from Power BI usually read "
            "a path from the author's machine; `bind` that step (usually "
            "`Source`) to a local .csv/.json file instead.\n"
            "- For a .pbix/.pbit/.xlsx file or a .pbip project: pq_list_queries, then "
            "pq_show_query or pq_eval with `member`.\n"
            "- Unsure whether a function is supported? pq_explain.\n"
            "pqtools never approximates: an unsupported construct is a typed "
            "error naming it (M_EVAL_UNSUPPORTED). Report that to the user "
            "rather than guessing what Power Query would have returned.\n"
            f"Files are readable only under: {roots}. Network connectors: {net}. "
            f"Database connectors: {db}. No tool modifies any file."
        )

    def tool_list(self) -> list[dict[str, Any]]:
        return [{"name": name, **spec} for name, (spec, _) in self.tools.items()]

    def _call(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or name not in self.tools:
            return _error(request_id, INVALID_PARAMS, f"Unknown tool: {name!r}")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _error(request_id, INVALID_PARAMS, "arguments must be an object")
        _, function = self.tools[name]
        # Every file a tool reads through `core._snapshot` (a `path`, a `bind`
        # file, a container's parts) is checked again once it is open.
        token = core._DESCRIPTOR_CHECK.set(self._check_descriptor)
        try:
            value = function(arguments)
        except ToolError as error:
            payload = {"code": error.code, "message": error.message}
            return _result(request_id, _content(payload, is_error=True))
        except (OSError, UnicodeDecodeError, MQueryError) as error:
            # The same three families `pq` turns into an exit-2 error line.
            code = getattr(error, "code", "M_IO_ERROR")
            payload = {"code": code, "message": str(error), **cli._where(error)}
            return _result(request_id, _content(payload, is_error=True))
        except RecursionError:
            payload = {
                "code": "M_EVAL_ERROR",
                "message": "the query nests too deeply to evaluate",
            }
            return _result(request_id, _content(payload, is_error=True))
        except MemoryError:
            payload = {
                "code": "M_EVAL_ERROR",
                "message": "the query ran out of memory",
            }
            return _result(request_id, _content(payload, is_error=True))
        except (ValueError, RuntimeError, ArithmeticError) as error:
            # Raised by Python under a builtin, not by pqtools' own checks -
            # `Number.Factorial(200000)` hits int-to-text's digit limit, and
            # `Number.Power(10.0, 100000)` overflows a float. Still a failure
            # of this query, so the model gets it as one.
            payload = {
                "code": "M_EVAL_ERROR",
                "message": f"{type(error).__name__}: {error}",
            }
            return _result(request_id, _content(payload, is_error=True))
        finally:
            core._DESCRIPTOR_CHECK.reset(token)
        return _result(request_id, _content(value, is_error=False))

    def _check_descriptor(self, fd: int, path: Path) -> None:
        self.policy.check_descriptor(fd, path, what=str(path))

    # ----------------------------------------------------------------- tools

    def _eval(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"source", "path", "member", "bind", "params", "max_rows"})
        member = _optional_str(arguments, "member")
        source, path = self._source_or_path(arguments)
        members: Mapping[str, str] = {}
        if path is not None:
            text, members = cli._eval_target(path, member)
        elif member is not None:
            text, members = cli._member_target(source, "<source>", member)
        else:
            text = source
        bindings: dict[str, Any] = {}
        for name, file in _str_map(arguments, "bind").items():
            bindings[name] = cli._load_binding(self._path(file, "bind"))
        for name, expression in _str_map(arguments, "params").items():
            bindings[name] = cli._eval_param_literal(name, expression, self.policy)
        max_rows = arguments.get("max_rows", DEFAULT_MAX_ROWS)
        if (
            isinstance(max_rows, bool)
            or not isinstance(max_rows, int)
            or not 1 <= max_rows <= MAX_MAX_ROWS
        ):
            raise ArgumentError(f"max_rows must be an integer 1..{MAX_MAX_ROWS}")
        result = evaluate(
            text, bindings=bindings, io=self.policy, members=members, name=member
        )
        # Through the CLI's own fallback, so a value `pq eval` refuses to
        # print (an unread database table) is refused here too, by name.
        value = cli._strict_json(result)
        if not isinstance(value, list):
            return {"result": value}
        reply: dict[str, Any] = {"rows": len(value)}
        if value and all(isinstance(row, dict) for row in value):
            reply["columns"] = list(value[0])
        elif isinstance(result, EmptyTable):
            reply["columns"] = list(result.columns)
        elif not value:
            # Said, not left to be inferred from an empty list: a model
            # reading `[]` would otherwise report "no columns" as a finding.
            reply["note"] = (
                "no rows. If this is a table, its columns are not known: "
                "a step in this query is one pqtools does not carry the "
                "columns of an empty table through (Power Query always "
                "does) - see SUPPORT-MATRIX.md"
            )
        reply["result"] = value[:max_rows]
        if len(value) > max_rows:
            reply["truncated"] = (
                f"showing the first {max_rows} of {len(value)} rows; "
                "raise max_rows to see more"
            )
        return reply

    def _check(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"source", "path"})
        source, path = self._source_or_path(arguments)
        if path is None:
            found = [item.as_dict() for item in check(source, "<source>")]
        else:
            found = self._cli_json(
                ["check", _literal(path, "check"), "--json"], ok={0, 2}
            )
        for item in found:
            help_ = diagnostic_help(str(item.get("code", "")))
            if help_ is not None:
                item["fix"] = help_.fix
        severities = [str(item.get("severity")) for item in found]
        return {
            "ok": "error" not in severities,
            "errors": severities.count("error"),
            "warnings": severities.count("warning"),
            "diagnostics": found,
        }

    def _format(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"source", "path"})
        source, path = self._source_or_path(arguments)
        if path is None:
            return format_source(source)
        if cli._is_container(path):
            return self._cli_text(["format", _literal(path, "format")])
        return format_source(cli._source(path))

    def _rename(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"source", "path", "old", "new"})
        old, new = _required_str(arguments, "old"), _required_str(arguments, "new")
        source, path = self._source_or_path(arguments)
        if path is None:
            return rename(source, old, new)
        if cli._is_container(path):
            return self._cli_text(
                ["rename", _literal(path, "rename"), "--old", old, "--new", new]
            )
        return rename(cli._source(path), old, new)

    def _list(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"path"})
        path = self._path(_required_str(arguments, "path"), "path")
        return self._cli_json(["list", _literal(path, "list"), "--json"], ok={0})

    def _show(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"path", "member"})
        path = self._path(_required_str(arguments, "path"), "path")
        return cli._eval_source(path, _optional_str(arguments, "member"))

    def _explain(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"name"})
        name = _required_str(arguments, "name")
        return self._cli_json(["explain", name, "--json"], ok={0})

    def _dependencies(self, arguments: dict[str, Any]) -> Any:
        _known(arguments, {"source", "path"})
        source, path = self._source_or_path(arguments)
        if path is None:
            return dependencies(source)
        return self._cli_json(
            ["dependencies", _literal(path, "dependencies"), "--json"], ok={0}
        )

    # --------------------------------------------------------------- helpers

    def _source_or_path(self, arguments: dict[str, Any]) -> tuple[str, Path | None]:
        source, path = arguments.get("source"), arguments.get("path")
        if (source is None) == (path is None):
            raise ArgumentError(
                "pass exactly one of `source` (M text) or `path` (a file)",
            )
        if source is not None:
            if not isinstance(source, str):
                raise ArgumentError("`source` must be a string")
            return source, None
        return "", self._path(path, "path")

    def _path(self, raw: Any, what: str) -> Path:
        """A tool's path argument, resolved and confined to the roots."""
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            raise ArgumentError(f"`{what}` must be a non-empty path")
        try:
            path = Path(raw).expanduser()
        except RuntimeError as error:  # `~nosuchuser/...`
            raise ArgumentError(f"`{what}`: {error}") from error
        if not path.is_absolute():
            path = self.base / path
        self.policy.check_file(path, what=what)
        if not path.exists():
            raise FileNotFoundError(f"{what}: no such file: {raw}")
        return path

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        """Run one `pq` command in-process and capture what it printed.

        Safe because the server answers one message at a time: nothing else
        can write to the redirected streams while a command runs, and the
        protocol writer holds the real stdout's binary buffer, not
        `sys.stdout`.
        """
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = cli.main(argv)
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 2
        return code, out.getvalue(), err.getvalue()

    def _cli_failure(self, err: str) -> ToolError:
        """The typed error a failed `pq` command reported, code and all.

        With `--json` it is one JSON object on stderr; without, the line
        `error CODE: message`. Either way the model sees the command's own
        code, not a code invented here.
        """
        for line in reversed(err.strip().splitlines()):
            with contextlib.suppress(ValueError):
                parsed = json.loads(line)
                if isinstance(parsed, dict) and "message" in parsed:
                    return ToolError(str(parsed.get("code")), str(parsed["message"]))
            match = re.match(r"(?:.*: )?error ([A-Z][A-Z0-9_]*): (.*)", line)
            if match:
                return ToolError(match.group(1), match.group(2))
        text = err.strip() or "the command failed without a message"
        return ToolError(MQueryError.code, text)

    def _cli_json(self, argv: list[str], ok: set[int]) -> Any:
        code, out, err = self._run_cli(argv)
        if code in ok and out.strip():
            with contextlib.suppress(ValueError):
                return json.loads(out)
        raise self._cli_failure(err or out)

    def _cli_text(self, argv: list[str]) -> str:
        code, out, err = self._run_cli(argv)
        if code == 0:
            return out
        raise self._cli_failure(err or out)


# --------------------------------------------------------------------- utils


def _annotations(open_world: bool = False) -> dict[str, Any]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": open_world,
    }


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _content(value: Any, is_error: bool) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        text = (
            text[:MAX_RESULT_CHARS]
            + f"\n\n[pqtools: output truncated at {MAX_RESULT_CHARS} of "
            f"{len(text)} characters]"
        )
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _literal(path: Path, verb: str) -> str:
    """`path` as an argument to `pq verb` that names exactly this one file.

    The verbs in `cli._BATCH_VERBS` expand globs, and the root check ran on
    this one path - a pattern must not be able to widen it to files that were
    never checked - so for those it is escaped. The others take the path as
    it is: escaping it there turned `report[1].xlsx` into a file name that
    does not exist.
    """
    return glob.escape(str(path)) if verb in cli._BATCH_VERBS else str(path)


def _no_constant(name: str) -> Any:
    """`NaN`, `Infinity` and `-Infinity` are not JSON; Python accepts them.

    Accepted, an `id` of NaN was echoed back as a bare `NaN` that a strict
    client cannot parse. Refused, the line is a parse error like any other.
    """
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    """A JSON number, refused if no float can hold it.

    `1e400` is valid JSON that Python reads as infinity, which `_send` cannot
    write back: an id of `1e400` ran the tool and then answered an internal
    error with the id lost. Refused here, it is a parse error, like `NaN`.
    """
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"{text} does not fit in a float")
    return value


def _known(arguments: dict[str, Any], allowed: set[str]) -> None:
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        raise ArgumentError(
            f"unknown argument(s): {', '.join(unknown)}; "
            f"this tool takes: {', '.join(sorted(allowed))}",
        )


def _required_str(arguments: dict[str, Any], name: str) -> str:
    value = arguments.get(name)
    if not isinstance(value, str) or not value:
        raise ArgumentError(f"`{name}` must be a non-empty string")
    return value


def _optional_str(arguments: dict[str, Any], name: str) -> str | None:
    if arguments.get(name) is None:
        return None
    return _required_str(arguments, name)


def _str_map(arguments: dict[str, Any], name: str) -> dict[str, str]:
    value = arguments.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and key and isinstance(item, str)
        for key, item in value.items()
    ):
        raise ArgumentError(f"`{name}` must be an object of string to string")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pqtools-mcp",
        description="Serve pqtools to AI agents over the Model Context Protocol "
        "(stdio). Read-only: no tool modifies a file.",
    )
    parser.add_argument(
        "--root",
        action="append",
        metavar="DIR",
        help="a directory tools and queries may read (repeatable; default: the "
        "current directory). Paths outside every root are refused.",
    )
    parser.add_argument(
        "--allow-net",
        action="store_true",
        help="let queries call Web.Contents/OData.Feed (off by default)",
    )
    parser.add_argument(
        "--allow-db",
        action="store_true",
        help="let queries open Sql.Database/Odbc/PostgreSQL/... (off by default)",
    )
    parser.add_argument(
        "--allow-private-net",
        action="store_true",
        help="with --allow-net, also allow loopback/private addresses",
    )
    parser.add_argument(
        "--allow-host",
        action="append",
        metavar="HOST",
        help="with --allow-net, only this host (repeatable)",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    roots: list[str] = []
    for raw in args.root or [os.getcwd()]:
        root = os.path.realpath(os.path.expanduser(raw))
        if not os.path.isdir(root):
            parser.error(f"--root {raw}: not a directory")
        roots.append(root)
    policy = IOPolicy(
        allow_net=args.allow_net,
        allow_db=args.allow_db,
        allow_private=args.allow_private_net,
        hosts=frozenset(host.lower() for host in args.allow_host or []),
        file_roots=tuple(roots),
    )
    server = Server(policy)
    # stderr only: stdout carries the protocol and nothing else.
    print(
        f"pqtools-mcp {server.version} on stdio; readable roots: {', '.join(roots)}",
        file=sys.stderr,
    )
    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        server.serve(sys.stdin.buffer, sys.stdout.buffer)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
