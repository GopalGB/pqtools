"""`pqtools-mcp`: the Model Context Protocol server agents talk to.

Three things are pinned here, in this order of importance:

1. **Confinement.** The model writes the M it evaluates, so every path - a
   tool argument, a `bind` file, or a `File.Contents` inside the query - must
   stay inside the server's roots, through `..` and symlinks alike.
2. **Read-only.** No tool changes a byte on disk.
3. **The wire.** JSON-RPC 2.0 over newline-delimited stdio, exercised through
   a real subprocess, so framing and stdout hygiene are tested as shipped.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from pqtools import io as pq_io
from pqtools import mcp_server
from pqtools.io import IOPolicy
from pqtools.mcp_server import LATEST_PROTOCOL_VERSION, PROTOCOL_VERSIONS, Server

_FIXTURES = Path(__file__).parent / "fixtures"
_REALWORLD = _FIXTURES / "realworld"
_CONNECTORS = _FIXTURES / "DataConnectors"


def _server(*roots: Path, **policy: Any) -> Server:
    return Server(IOPolicy(file_roots=tuple(str(root) for root in roots), **policy))


def _call(server: Server, tool: str, **arguments: Any) -> tuple[bool, Any]:
    """Call `tool`; return (is_error, decoded text payload)."""
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    )
    assert reply is not None and "result" in reply, reply
    result = reply["result"]
    text = result["content"][0]["text"]
    try:
        payload = json.loads(text)
    except ValueError:
        payload = text
    return bool(result["isError"]), payload


def _ok(server: Server, tool: str, **arguments: Any) -> Any:
    is_error, payload = _call(server, tool, **arguments)
    assert not is_error, payload
    return payload


def _fails(server: Server, tool: str, code: str, **arguments: Any) -> str:
    is_error, payload = _call(server, tool, **arguments)
    assert is_error, payload
    assert payload["code"] == code, payload
    return str(payload["message"])


# --------------------------------------------------------------- the tools


def test_eval_runs_a_real_power_bi_query_with_its_source_bound() -> None:
    # The query names C:\Users\Analyst\...; `bind` substitutes the local CSV
    # exactly as `pq eval --bind` does, and the answer is the fixture's own.
    scenario = _REALWORLD / "02_group_and_aggregate"
    reply = _ok(
        _server(_REALWORLD),
        "pq_eval",
        path=str(scenario / "query.pq"),
        bind={"Source": str(scenario / "transactions.csv")},
    )
    expected = json.loads((scenario / "expected.json").read_text(encoding="utf-8"))
    assert reply["result"] == expected
    assert reply["rows"] == len(expected)
    assert reply["columns"] == list(expected[0])
    assert "truncated" not in reply


def test_eval_without_bind_names_the_way_forward() -> None:
    # The query reads C:\Users\Analyst\..., the authoring machine's path.
    # On Windows that is absolute and outside the root, so it is refused; on
    # Linux and macOS it is a relative name, which resolves under the first
    # root and is not there. Either way the error must point at `bind` - the
    # real fix - not only at widening the roots. (This test used to expect
    # the refusal everywhere only because a relative path resolved against
    # the test process's working directory.)
    message = _fails(
        _server(_REALWORLD),
        "pq_eval",
        "M_IO_BLOCKED" if os.name == "nt" else "M_EVAL_ERROR",
        path=str(_REALWORLD / "02_group_and_aggregate" / "query.pq"),
    )
    assert "bind" in message


def test_eval_of_inline_source_and_params() -> None:
    server = _server(_REALWORLD)
    assert _ok(server, "pq_eval", source="1 + 1") == {"result": 2}
    reply = _ok(
        server,
        "pq_eval",
        source="let Start = 0, Result = Date.Year(Start) in Result",
        params={"Start": "#date(2024, 3, 1)"},
    )
    assert reply == {"result": 2024}


def test_eval_truncates_long_results_and_says_so() -> None:
    reply = _ok(_server(_REALWORLD), "pq_eval", source="{1..250}", max_rows=3)
    assert reply["result"] == [1, 2, 3]
    assert reply["rows"] == 250
    assert "250" in reply["truncated"]


@pytest.mark.parametrize("bad", [0, -1, 10_001, "5", True, 2.5])
def test_eval_rejects_a_bad_max_rows(bad: Any) -> None:
    _fails(_server(_REALWORLD), "pq_eval", "M_MCP_ARGUMENTS", source="1", max_rows=bad)


def test_eval_refuses_what_it_cannot_run_exactly() -> None:
    server = _server(_REALWORLD)
    message = _fails(
        server, "pq_eval", "M_IO_BLOCKED", source='Web.Contents("https://example.com")'
    )
    assert "--allow-net" in message


def test_check_reports_diagnostics_with_a_fix() -> None:
    reply = _ok(_server(_REALWORLD), "pq_check", source="let a = 1, a = 2 in a")
    assert reply["ok"] is False
    assert reply["errors"] == 2
    codes = {item["code"] for item in reply["diagnostics"]}
    assert codes == {"M001"}
    assert all(item["fix"] for item in reply["diagnostics"])


def test_check_of_a_clean_file_is_ok() -> None:
    query = _REALWORLD / "02_group_and_aggregate" / "query.pq"
    reply = _ok(_server(_REALWORLD), "pq_check", path=str(query))
    assert reply["ok"] is True
    assert reply["errors"] == 0


def test_check_reports_a_parse_error_as_a_finding_not_a_failure() -> None:
    reply = _ok(_server(_REALWORLD), "pq_check", source="let a = in a")
    assert reply["ok"] is False
    assert reply["diagnostics"][0]["code"] == "M_PARSE_ERROR"


def test_format_and_rename_return_text() -> None:
    server = _server(_REALWORLD)
    assert _ok(server, "pq_format", source="let a=1,b=a+1 in b") == (
        "let a = 1, b = a + 1 in b"
    )
    renamed = _ok(
        server,
        "pq_rename",
        source='let Source = "Source", Next = Source in Next',
        old="Source",
        new="Data",
    )
    # The string literal that happens to match is untouched.
    assert renamed == 'let Data = "Source", Next = Data in Next'


def test_list_and_show_the_members_of_a_bom_connector() -> None:
    server = _server(_CONNECTORS)
    listed = _ok(server, "pq_list_queries", path=str(_CONNECTORS / "HelloWorld.pq"))
    names = [item["name"] for item in listed]
    assert names == ["HelloWorld.Contents"]
    shown = _ok(
        server,
        "pq_show_query",
        path=str(_CONNECTORS / "HelloWorld.pq"),
        member="HelloWorld.Contents",
    )
    assert shown.startswith("(optional message as text) =>")


def test_explain_and_dependencies() -> None:
    server = _server(_REALWORLD)
    assert _ok(server, "pq_explain", name="Table.Group")["supported"] is True
    assert _ok(server, "pq_explain", name="M_MCP_ARGUMENTS")["code"] == (
        "M_MCP_ARGUMENTS"
    )
    assert _ok(server, "pq_dependencies", source="Table.RowCount(Csv.Document(x))") == [
        "Csv.Document",
        "Table.RowCount",
    ]


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"source": "1", "path": "q.pq"},
        {"source": 1},
        {"source": "1", "surprise": True},
        {"source": "1", "bind": {"Source": 3}},
    ],
)
def test_bad_arguments_are_a_tool_error_the_model_can_read(
    arguments: dict[str, Any],
) -> None:
    _fails(_server(_REALWORLD), "pq_eval", "M_MCP_ARGUMENTS", **arguments)


# ------------------------------------------------------------- confinement


@pytest.fixture
def jail(tmp_path: Path) -> Path:
    """A root holding one query and one CSV, beside a secret outside it."""
    root = tmp_path / "root"
    root.mkdir()
    (root / "data.csv").write_text("a,b\n1,x\n2,y\n", encoding="utf-8")
    (root / "query.pq").write_text(
        'let S = Csv.Document(File.Contents("data.csv")) in S', encoding="utf-8"
    )
    (tmp_path / "secret.txt").write_text("TOP SECRET", encoding="utf-8")
    return root


def test_a_query_cannot_read_outside_the_roots(jail: Path) -> None:
    server = _server(jail)
    secret = jail.parent / "secret.txt"
    for path in (secret, jail / ".." / "secret.txt"):
        message = _fails(
            server,
            "pq_eval",
            "M_IO_BLOCKED",
            source=f'Text.FromBinary(File.Contents("{path.as_posix()}"))',
        )
        assert "TOP SECRET" not in message
    _fails(
        server,
        "pq_eval",
        "M_IO_BLOCKED",
        source=f'Folder.Files("{jail.parent.as_posix()}")',
    )


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_symlink_inside_a_root_does_not_lead_out_of_it(jail: Path) -> None:
    link = jail / "innocent.csv"
    try:
        link.symlink_to(jail.parent / "secret.txt")
    except OSError:  # pragma: no cover - Windows without the privilege
        pytest.skip("cannot create symlinks here")
    server = _server(jail)
    _fails(server, "pq_eval", "M_IO_BLOCKED", source="1", bind={"S": str(link)})
    _fails(
        server,
        "pq_eval",
        "M_IO_BLOCKED",
        source=f'Text.FromBinary(File.Contents("{link.as_posix()}"))',
    )


def test_tool_paths_and_bind_files_are_confined_too(jail: Path) -> None:
    server = _server(jail)
    secret = str(jail.parent / "secret.txt")
    _fails(server, "pq_show_query", "M_IO_BLOCKED", path=secret)
    _fails(server, "pq_list_queries", "M_IO_BLOCKED", path=secret)
    _fails(server, "pq_check", "M_IO_BLOCKED", path=secret)
    _fails(server, "pq_eval", "M_IO_BLOCKED", source="S", bind={"S": secret})


def test_relative_paths_resolve_against_the_first_root(jail: Path) -> None:
    server = _server(jail)
    reply = _ok(server, "pq_eval", path="query.pq", bind={"S": "data.csv"})
    # `S` is a Csv.Document step, so the bound file is read as Csv.Document
    # reads it, the way `--bind` does: no header promoted.
    assert reply["result"] == [
        {"Column1": "a", "Column2": "b"},
        {"Column1": "1", "Column2": "x"},
        {"Column1": "2", "Column2": "y"},
    ]


def test_a_glob_in_a_path_is_not_expanded(jail: Path) -> None:
    # The root check runs on the one path given; a pattern must not widen
    # it to files that were never checked.
    (jail / "other.pq").write_text("1", encoding="utf-8")
    server = _server(jail)
    _fails(server, "pq_list_queries", "M_IO_ERROR", path=str(jail / "*.pq"))


def test_no_tool_changes_anything_on_disk(jail: Path) -> None:
    def snapshot() -> dict[str, tuple[str, int]]:
        return {
            str(path): (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                path.stat().st_mtime_ns,
            )
            for path in sorted(jail.parent.rglob("*"))
            if path.is_file()
        }

    messy = jail / "messy.pq"
    messy.write_text("let a=1,b=a+1 in b", encoding="utf-8")
    before = snapshot()
    server = _server(jail)
    for tool, arguments in [
        ("pq_format", {"path": str(messy)}),
        ("pq_rename", {"path": str(messy), "old": "a", "new": "z"}),
        ("pq_check", {"path": str(messy)}),
        ("pq_eval", {"path": str(messy)}),
        ("pq_list_queries", {"path": str(messy)}),
        ("pq_show_query", {"path": str(messy)}),
        ("pq_dependencies", {"path": str(messy)}),
    ]:
        _call(server, tool, **arguments)
    assert snapshot() == before


def test_network_and_database_access_is_the_operators_call() -> None:
    closed = {tool["name"]: tool for tool in _server(_REALWORLD).tool_list()}
    opened = {
        tool["name"]: tool for tool in _server(_REALWORLD, allow_net=True).tool_list()
    }
    for name, tool in closed.items():
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["annotations"]["openWorldHint"] is False
        assert "allow_net" not in json.dumps(tool["inputSchema"]), name
    assert opened["pq_eval"]["annotations"]["openWorldHint"] is True


def test_a_server_without_roots_is_refused() -> None:
    with pytest.raises(ValueError):
        Server(IOPolicy())


def test_main_refuses_a_root_that_is_not_a_directory(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exit_:
        mcp_server.main(["--root", str(tmp_path / "missing")])
    assert exit_.value.code == 2


# ---------------------------------------------------------------- the wire


def test_initialize_negotiates_the_protocol_version() -> None:
    server = _server(_REALWORLD)
    for requested in PROTOCOL_VERSIONS:
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "initialize",
                "params": {"protocolVersion": requested, "capabilities": {}},
            }
        )
        assert reply is not None
        assert reply["result"]["protocolVersion"] == requested
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "initialize",
            "params": {"protocolVersion": "2099-01-01"},
        }
    )
    assert reply is not None
    result = reply["result"]
    assert result["protocolVersion"] == LATEST_PROTOCOL_VERSION
    assert result["serverInfo"]["name"] == "pqtools"
    assert "tools" in result["capabilities"]
    assert str(_REALWORLD) in result["instructions"]


def test_long_output_is_cut_and_says_so() -> None:
    content = mcp_server._content("x" * (mcp_server.MAX_RESULT_CHARS + 10), False)
    text = content["content"][0]["text"]
    assert text.startswith("x" * 100)
    assert "truncated" in text
    assert len(text) < mcp_server.MAX_RESULT_CHARS + 200


def _session(
    root: Path,
    lines: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Run the real server process on `lines`; return every reply it wrote."""
    completed = subprocess.run(
        [sys.executable, "-m", "pqtools.mcp_server", "--root", str(root)],
        input="".join(line + "\n" for line in lines).encode("utf-8"),
        capture_output=True,
        timeout=120,
        check=False,
        cwd=cwd,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr.decode()
    # Every byte on stdout is protocol: one JSON value per line, nothing else.
    out = completed.stdout.decode("utf-8")
    assert out.endswith("\n")
    return [json.loads(line, parse_constant=_not_json) for line in out.splitlines()]


def _not_json(name: str) -> Any:
    raise AssertionError(f"the server wrote {name}, which is not JSON")


def test_a_full_stdio_session(tmp_path: Path) -> None:
    def request(id_: int, method: str, params: dict[str, Any] | None = None) -> str:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": id_, "method": method}
        if params is not None:
            message["params"] = params
        return json.dumps(message)

    replies = _session(
        tmp_path,
        [
            request(1, "initialize", {"protocolVersion": "2025-06-18"}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            request(2, "tools/list"),
            request(
                3,
                "tools/call",
                {
                    "name": "pq_eval",
                    "arguments": {"source": 'Text.Upper("ünïcode")'},
                },
            ),
            request(4, "ping"),
            # The 2026-07-28 probe: answering "method not found" is what
            # makes a modern client fall back to the handshake.
            request(5, "server/discover"),
            "this is not json",
            json.dumps(
                [json.loads(request(6, "ping")), json.loads(request(7, "ping"))]
            ),
            request(8, "tools/call", {"name": "no_such_tool", "arguments": {}}),
            json.dumps({"id": 9, "method": "ping"}),
        ],
    )
    by_id: dict[Any, Any] = {}
    for reply in replies:
        for item in reply if isinstance(reply, list) else [reply]:
            by_id[item.get("id")] = item
    # The notification got no reply; everything else got exactly one.
    assert sorted(key for key in by_id if key is not None) == [
        1,
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
    ]
    assert by_id[1]["result"]["protocolVersion"] == "2025-06-18"
    assert {tool["name"] for tool in by_id[2]["result"]["tools"]} == {
        "pq_eval",
        "pq_check",
        "pq_format",
        "pq_rename",
        "pq_list_queries",
        "pq_show_query",
        "pq_explain",
        "pq_dependencies",
    }
    call = by_id[3]["result"]
    assert call["isError"] is False
    assert json.loads(call["content"][0]["text"]) == {"result": "ÜNÏCODE"}
    assert by_id[4]["result"] == {}
    assert by_id[5]["error"]["code"] == mcp_server.METHOD_NOT_FOUND
    assert by_id[None]["error"]["code"] == mcp_server.PARSE_ERROR
    batches = [reply for reply in replies if isinstance(reply, list)]
    assert [[item["id"] for item in batch] for batch in batches] == [[6, 7]]
    assert by_id[8]["error"]["code"] == mcp_server.INVALID_PARAMS
    assert by_id[9]["error"]["code"] == mcp_server.INVALID_REQUEST  # no "jsonrpc"


def test_the_installed_entry_point_reports_its_version() -> None:
    completed = subprocess.run(
        [sys.executable, "-m", "pqtools.mcp_server", "--version"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0
    assert completed.stdout.startswith("pqtools-mcp ")


# ------------------------------------------------- found by the 0.11.0 review


def test_no_single_message_ends_the_session(tmp_path: Path) -> None:
    """Each of these ended the server process, or was answered when it must
    not be; the session must survive all of them and still answer a ping.

    Positive control: before the fix, the first line (JSON nested deeper than
    the decoder recurses) ended the process with a RecursionError traceback,
    and a lone surrogate in any reply ended it with a UnicodeEncodeError.
    """

    def call(id_: Any, name: Any, arguments: dict[str, Any]) -> str:
        return json.dumps(
            {
                "jsonrpc": "2.0",
                "id": id_,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )

    lines = [
        "[" * 100_000,
        '{"jsonrpc":"2.0","id":"\\ud800","method":"ping"}',
        '{"jsonrpc":"2.0","id":3,"method":"no\\ud800"}',
        call(4, "pq_eval", {"source": "Character.FromNumber(55296)"}),
        call(5, ["pq_eval"], {}),
        '{"jsonrpc":"2.0","id":6,"result":{}}',
        '{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
        '{"jsonrpc":"2.0","id":1e400,"method":"tools/call",'
        '"params":{"name":"pq_eval","arguments":{"source":"1"}}}',
        '{"jsonrpc":"2.0","id":7,"method":"ping"}',
    ]
    written = _session(tmp_path, lines)
    # The over-deep line, the NaN id and the 1e400 id are parse errors, id
    # null. The NaN one was echoed back as a bare `NaN`, which `_session` now
    # refuses; the 1e400 one (valid JSON, infinity to Python) ran the tool and
    # then answered an internal error.
    unparsed = [r for r in written if r.get("id") is None]
    assert [r["error"]["code"] for r in unparsed] == [mcp_server.PARSE_ERROR] * 3
    replies = {json.dumps(r.get("id")): r for r in written}
    assert replies[json.dumps("\ud800")]["result"] == {}
    assert replies["3"]["error"]["code"] == mcp_server.METHOD_NOT_FOUND
    assert replies["4"]["result"]["isError"] is False
    assert (
        "\ud800" in json.loads(replies["4"]["result"]["content"][0]["text"])["result"]
    )
    assert replies["5"]["error"]["code"] == mcp_server.INVALID_PARAMS
    assert "6" not in replies, "a client's reply is never answered"
    assert replies["7"]["result"] == {}


def test_relative_paths_inside_m_resolve_against_the_first_root(
    jail: Path, tmp_path: Path
) -> None:
    """A relative `path` argument resolved against the first root, but a
    relative path inside the M resolved against the server's working
    directory - and was then refused as "outside" a root it was in."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "pq_eval",
            "arguments": {"source": 'Text.FromBinary(File.Contents("data.csv"))'},
        },
    }
    (reply,) = _session(jail, [json.dumps(request)], cwd=elsewhere)
    assert reply["result"]["isError"] is False, reply
    text = json.loads(reply["result"]["content"][0]["text"])["result"]
    assert text.startswith("a,b")


@pytest.mark.skipif(os.name == "nt", reason="a relative program path is POSIX")
def test_a_relative_mquery_node_still_names_the_same_node(
    jail: Path, tmp_path: Path
) -> None:
    """The server used to `chdir` into the first root, so MQUERY_NODE given
    as a path relative to where it was started then named nothing, and every
    tool that parses M failed. Relative M paths are anchored to the root
    instead, and the working directory is left alone.

    Positive control: with the `chdir` back, `pq_format` fails with a
    NodeError.
    """
    node = shutil.which("node")
    if node is None:  # pragma: no cover - the suite needs node anyway
        pytest.skip("node is not on PATH")
    started_in = tmp_path / "started-in"
    (started_in / "bin").mkdir(parents=True)
    (started_in / "bin" / "node").symlink_to(node)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "pq_format", "arguments": {"source": "let a=1 in a"}},
    }
    env = {**os.environ, "MQUERY_NODE": "bin/node"}
    (reply,) = _session(jail, [json.dumps(request)], cwd=started_in, env=env)
    assert reply["result"]["isError"] is False, reply


def test_the_roots_are_compared_as_the_kernel_spells_them(
    jail: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file a descriptor holds is named by the kernel; the roots were
    named as typed. On a case-insensitive macOS volume `--root ~/DATA`
    reaches `~/data`, `F_GETPATH` answers `~/data/...`, and every read in the
    root was refused. Modelled here by a kernel that spells the root's folder
    in capitals, for the descriptors of the root and of a file in it alike.

    Positive control: with the roots compared as typed, both calls are
    M_IO_BLOCKED.
    """
    if pq_io._path_of_descriptor(0) is None:
        pytest.skip("this OS cannot name a descriptor; the identity check runs")
    typed, shouted = str(jail), str(jail.parent / jail.name.upper())
    real = pq_io._path_of_descriptor

    def kernel(fd: int) -> str | None:
        held = real(fd)
        return None if held is None else held.replace(typed, shouted, 1)

    monkeypatch.setattr(pq_io, "_path_of_descriptor", kernel)
    server = _server(jail)
    assert _ok(server, "pq_format", path="query.pq").startswith("let")
    reply = _ok(server, "pq_eval", source='Text.FromBinary(File.Contents("data.csv"))')
    assert reply["result"].startswith("a,b")


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_link_swapped_after_the_check_does_not_lead_out(
    jail: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """File.Contents checked the PATH, then read it: a symlink swapped in
    between led out of the root (a review won 402 of 4,000 such races). The
    swap is forced here: the link names a file inside the root whenever the
    path is checked, and the secret outside it the moment the check returns.

    Positive control: the read-the-path-after-checking-it code returns the
    secret.
    """
    inside = jail / "data.csv"
    outside = jail.parent / "secret.txt"
    link = jail / "flip.csv"

    def point(target: Path) -> None:
        link.unlink(missing_ok=True)
        link.symlink_to(target)

    try:
        point(inside)
    except OSError:  # pragma: no cover - Windows without the privilege
        pytest.skip("cannot create symlinks here")
    real_check = IOPolicy.check_file

    def racing_check(self: IOPolicy, path: Any, *, what: str) -> None:
        swapped = Path(path) == link
        if swapped:
            point(inside)
        real_check(self, path, what=what)
        if swapped:
            point(outside)

    monkeypatch.setattr(IOPolicy, "check_file", racing_check)
    message = _fails(
        _server(jail),
        "pq_eval",
        "M_IO_BLOCKED",
        source=f'Text.FromBinary(File.Contents("{link.as_posix()}"))',
    )
    assert "TOP SECRET" not in message


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs FIFOs")
def test_file_contents_on_a_fifo_is_refused_not_a_hang(jail: Path) -> None:
    """Opening a FIFO with no writer blocks forever, and the server answers
    one message at a time, so one such call hung every later request too.

    Positive control: the plain read never answers (the session times out).
    """
    fifo = jail / "pipe"
    os.mkfifo(fifo)
    source = f'Text.FromBinary(File.Contents("{fifo.as_posix()}"))'
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "pq_eval", "arguments": {"source": source}},
    }
    (reply,) = _session(jail, [json.dumps(request)])
    payload = json.loads(reply["result"]["content"][0]["text"])
    assert payload["code"] == "M_IO_BLOCKED", payload
    assert "not a regular file" in payload["message"]


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_a_folder_listing_leaves_out_a_link_that_leads_out(jail: Path) -> None:
    """Folder.Files listed `root/link.csv -> ../secret.txt` with the outside
    file's size and dates; under the roots it is left out of the listing."""
    try:
        (jail / "link.csv").symlink_to(jail.parent / "secret.txt")
    except OSError:  # pragma: no cover - Windows without the privilege
        pytest.skip("cannot create symlinks here")
    server = _server(jail)
    for builtin in ("Folder.Files", "Folder.Contents"):
        reply = _ok(
            server,
            "pq_eval",
            source=f'Table.Column({builtin}("{jail.as_posix()}"), "Name")',
        )
        assert "data.csv" in reply["result"]
        assert "link.csv" not in reply["result"], builtin


def test_rename_takes_a_path_with_glob_characters_as_it_is(tmp_path: Path) -> None:
    """The path was glob-escaped for every verb, but `rename` does not expand
    globs, so `report[1]` became a name that does not exist."""
    folder = tmp_path / "we[1]rd"
    folder.mkdir()
    (folder / "q.pq").write_text("let Source = 1, B = Source + 1 in B")
    reply = _ok(_server(tmp_path), "pq_rename", path="we[1]rd", old="Source", new="Src")
    assert "Src = 1" in reply


def test_a_zip_member_that_would_decompress_past_the_limit_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1.5 MB .pbix whose DataMashup declared 1.5 GiB of zeros drove
    `pq_list_queries` to 3 GB of memory. The declared size is checked before
    a member is read. (The limit is lowered here so the test stays small.)"""
    import zipfile

    from pqtools import containers

    monkeypatch.setattr(containers, "_MAX_MEMBER_BYTES", 1000)
    report = tmp_path / "bomb.pbix"
    with zipfile.ZipFile(report, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("DataMashup", b"\0" * 100_000)
    message = _fails(
        _server(tmp_path), "pq_list_queries", "M_CONTAINER_ERROR", path="bomb.pbix"
    )
    assert "over the 1000-byte limit" in message


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
@pytest.mark.parametrize("via", ["path", "bind"])
def test_a_directory_swapped_after_the_check_does_not_lead_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """A tool's `path` or `bind` file was checked by name and read later, so
    a DIRECTORY on that path swapped for a symlink in between led out of the
    root (a review leaked the outside file in about a quarter of 2,000 raced
    calls). The swap is forced here: `root/d` is the inside folder whenever a
    path under it is checked, and the outside one the moment the check
    returns.

    Positive control: before reads were checked by descriptor, both return
    the outside file's text.
    """
    root, inside, outside = (
        tmp_path / "root",
        tmp_path / "root" / "real",
        tmp_path / "out",
    )
    inside.mkdir(parents=True)
    outside.mkdir()
    for folder, word in ((inside, "inside"), (outside, "TOPSECRET")):
        (folder / "f.pq").write_text(f"let {word} = 1 in {word}", encoding="utf-8")
        (folder / "f.csv").write_text(f"a\n{word}\n", encoding="utf-8")
    link = root / "d"

    def point(target: Path) -> None:
        link.unlink(missing_ok=True)
        link.symlink_to(target, target_is_directory=True)

    try:
        point(inside)
    except OSError:  # pragma: no cover - Windows without the privilege
        pytest.skip("cannot create symlinks here")
    real_check = IOPolicy.check_file

    def racing_check(self: IOPolicy, path: Any, *, what: str) -> None:
        swapped = str(path).startswith(str(link))
        if swapped:
            point(inside)
        real_check(self, path, what=what)
        if swapped:
            point(outside)

    monkeypatch.setattr(IOPolicy, "check_file", racing_check)
    server = _server(root)
    if via == "path":
        message = _fails(server, "pq_format", "M_IO_BLOCKED", path="d/f.pq")
    else:
        message = _fails(
            server, "pq_eval", "M_IO_BLOCKED", source="S", bind={"S": "d/f.csv"}
        )
    assert "TOPSECRET" not in message


def test_a_float_overflow_under_a_builtin_is_a_tool_error() -> None:
    message = _fails(
        _server(_REALWORLD),
        "pq_eval",
        "M_EVAL_ERROR",
        source="Number.Power(10.0, 100000)",
    )
    assert "OverflowError" in message
