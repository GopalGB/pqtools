"""What a query can see and where a failure is reported.

Four behaviours added together, because each was found by using `pq eval`
and the MCP server the way an agent does - on an ordinary CSV, on a report
whose queries use each other, and on a query that fails:

- `--bind` on a `Csv.Document` step reads the file as Csv.Document does.
- A query in a section document or a .pbix/.xlsx can name the others.
- An evaluation error says which step, and which other query, it was in.
- JSON output is JSON: no bare Infinity/NaN, no Python repr in a message.

Checked by running this file with `src/` stashed: 30 of the 36 tests fail
on the code before the change. The other six pin what must stay as it was -
a non-Csv.Document step replaced whole, rows passed from Python used as
given, a query nothing names never evaluated, `try` seeing the bare message.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

import pqtools
from pqtools import containers
from pqtools.cli import _load_binding, main
from pqtools.evaluate import BoundFile, EvalError, UnsupportedError, evaluate
from pqtools.io import IOPolicy
from pqtools.mcp_server import Server

# One step a line, as Power BI's Advanced Editor shows it.
POWER_BI_CSV_QUERY = (
    "let\n"
    '    Source = Csv.Document(File.Contents("C:\\Users\\Analyst\\sales.csv"), '
    '[Delimiter=",", Columns=2, Encoding=65001, QuoteStyle=QuoteStyle.None]),\n'
    '    #"Promoted Headers" = Table.PromoteHeaders(Source, '
    "[PromoteAllScalars=true]),\n"
    '    #"Changed Type" = Table.TransformColumnTypes(#"Promoted Headers", '
    '{{"Region", type text}, {"Amount", type number}})\n'
    "in\n"
    '    #"Changed Type"\n'
)


def _write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_text(text, encoding=encoding)
    return path


def _strict(text: str) -> Any:
    """Parse as a strict JSON reader would: Infinity and NaN are errors."""

    def refuse(name: str) -> Any:
        raise ValueError(f"{name} is not JSON")

    return json.loads(text, parse_constant=refuse)


# --------------------------------------------------------------------------
# --bind on a Csv.Document step
# --------------------------------------------------------------------------


def test_an_ordinary_csv_bound_to_a_power_bi_query_keeps_its_header(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The query Power BI writes, the CSV anyone has.

    The bound rows used to arrive already keyed by the header line, so
    `Table.PromoteHeaders` promoted the first data row and the real header
    was gone: "column not found: Region" against a file that plainly has it.
    """
    query = _write(tmp_path / "q.pq", POWER_BI_CSV_QUERY)
    data = _write(tmp_path / "sales.csv", "Region,Amount\nEast,100\nWest,250.5\n")
    assert main(["eval", str(query), "--bind", f"Source={data}"]) == 0
    assert _strict(capsys.readouterr().out) == [
        {"Region": "East", "Amount": 100},
        {"Region": "West", "Amount": 250.5},
    ]


def test_without_a_typed_step_the_old_answer_was_silently_wrong(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No later step names a column, so nothing failed: three rows came back
    # as two, under a header made of the first row's values.
    query = _write(
        tmp_path / "q.pq",
        'let Source = Csv.Document(File.Contents("x.csv")), '
        "P = Table.PromoteHeaders(Source) in P",
    )
    data = _write(tmp_path / "d.csv", "k,v\na,1\nb,2\nc,3\n")
    assert main(["eval", str(query), "--bind", f"Source={data}"]) == 0
    rows = _strict(capsys.readouterr().out)
    assert rows == [{"k": "a", "v": "1"}, {"k": "b", "v": "2"}, {"k": "c", "v": "3"}]


def test_the_steps_own_csv_options_apply_to_the_bound_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A `;`-separated, Windows-1252 file: unreadable as comma-separated
    # UTF-8, and exactly what the step's own options describe.
    query = _write(
        tmp_path / "q.pq",
        'let Source = Csv.Document(File.Contents("x.csv"), '
        '[Delimiter=";", Encoding=1252]), P = Table.PromoteHeaders(Source) in P',
    )
    data = tmp_path / "d.csv"
    data.write_bytes("Stadt;Preis\nK\xf6ln;5\n".encode("cp1252"))
    assert main(["eval", str(query), "--bind", f"Source={data}"]) == 0
    assert _strict(capsys.readouterr().out) == [{"Stadt": "K\xf6ln", "Preis": "5"}]


def test_a_file_of_any_extension_bound_to_a_csv_document_step_is_parsed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    query = _write(
        tmp_path / "q.pq",
        'let Source = Csv.Document(File.Contents("x.txt"), [Delimiter="#(tab)"]) '
        "in Source",
    )
    data = _write(tmp_path / "d.tsv", "a\tb\n1\t2\n")
    assert main(["eval", str(query), "--bind", f"Source={data}"]) == 0
    assert _strict(capsys.readouterr().out) == [
        {"Column1": "a", "Column2": "b"},
        {"Column1": "1", "Column2": "2"},
    ]


def test_a_step_that_is_not_csv_document_is_still_replaced_whole(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A database step has no reading of a CSV's bytes; the file stands in
    # for its result, a table with the header line as column names.
    query = _write(
        tmp_path / "q.pq",
        'let Source = Sql.Database("srv", "db"), '
        'Orders = Source{[Schema="dbo", Item="Orders"]}[Data], '
        'Big = Table.SelectRows(Orders, each [qty] <> "1") in Big',
    )
    data = _write(tmp_path / "orders.csv", "id,qty\n1,1\n2,5\n")
    assert main(["eval", str(query), "--bind", f"Orders={data}"]) == 0
    assert _strict(capsys.readouterr().out) == [{"id": "2", "qty": "5"}]


def test_a_step_wrapping_csv_document_is_replaced_whole(tmp_path: Path) -> None:
    # Promotion written into the same step: its result has named columns,
    # so the header-keyed rows are the right stand-in and nothing is run.
    data = _write(tmp_path / "d.csv", "k,v\na,1\n")
    source = (
        'let Source = Table.PromoteHeaders(Csv.Document(File.Contents("x.csv"))) '
        "in Source"
    )
    assert evaluate(source, bindings={"Source": _load_binding(data)}) == [
        {"k": "a", "v": "1"}
    ]


def test_a_name_that_shadows_csv_document_is_not_the_library_call(
    tmp_path: Path,
) -> None:
    data = _write(tmp_path / "d.csv", "k,v\na,1\n")
    source = (
        'let Csv.Document = (x) => error "not the library", '
        'Source = Csv.Document("anything") in Source'
    )
    assert evaluate(source, bindings={"Source": _load_binding(data)}) == [
        {"k": "a", "v": "1"}
    ]


def test_a_bound_step_nothing_uses_is_never_read(tmp_path: Path) -> None:
    # Invalid as UTF-8 and bound to a step the result does not depend on.
    data = tmp_path / "d.csv"
    data.write_bytes(b"\xff\xfe\x00")
    source = 'let Unused = Sql.Database("s", "d"), X = 1 in X'
    assert evaluate(source, bindings={"Unused": _load_binding(data)}) == 1


def test_rows_passed_from_python_are_used_as_given() -> None:
    # `bindings` holding a value, not a file, is untouched by any of this.
    source = (
        'let Source = Csv.Document(File.Contents("x.csv")), '
        "N = Table.RowCount(Source) in N"
    )
    assert evaluate(source, bindings={"Source": [{"a": 1}, {"a": 2}]}) == 2


def test_a_bound_file_keeps_its_bytes_and_reads_rows_once() -> None:
    calls: list[int] = []

    def read() -> list[dict[str, str]]:
        calls.append(1)
        return [{"a": "1"}]

    bound = BoundFile(b"a\n1\n", read)
    assert bound.data == b"a\n1\n"
    assert bound.value == bound.value == [{"a": "1"}]
    assert calls == [1]


# --------------------------------------------------------------------------
# Queries that use other queries
# --------------------------------------------------------------------------

REPORT = """section Section1;

shared Rate = 2 meta [IsParameterQuery = true];

shared Raw = let
    Source = Csv.Document(File.Contents("C:\\data\\raw.csv"), [Delimiter = ";"]),
    Promoted = Table.PromoteHeaders(Source),
    Typed = Table.TransformColumnTypes(Promoted, {{"v", type number}})
in
    Typed;

shared Scaled = let
    Source = Raw,
    Added = Table.AddColumn(Source, "scaled", each [v] * Rate)
in
    Added;

shared fnFact = (n) => if n <= 1 then 1 else n * @fnFact(n - 1);

shared Five = fnFact(5);

shared Broken = let
    Source = #table({"a"}, {{1}}),
    Filtered = Table.SelectRows(Source, each [missing] > 0)
in
    Filtered;

shared UsesBroken = Table.RowCount(Broken);

shared Ping = Pong;

shared Pong = Ping;

shared Lonely = 42;
"""


@pytest.fixture
def report(tmp_path: Path) -> Path:
    _write(tmp_path / "raw.csv", "k;v\na;1\nb;2\n")
    return _write(tmp_path / "report.pq", REPORT)


def _eval(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["eval", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_query_names_another_and_a_function_query(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # "Section member expressions may refer to other section members within
    # the same section directly by member name" (m-spec-sections).
    code, out, _ = _eval(capsys, str(report), "--member", "Five")
    assert (code, _strict(out)) == (0, 120)


def test_a_step_of_another_query_is_bound_with_the_section_access_mark(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _eval(
        capsys,
        str(report),
        "--member",
        "Scaled",
        "--bind",
        f"Raw!Source={report.parent / 'raw.csv'}",
    )
    assert code == 0
    assert _strict(out) == [
        {"k": "a", "v": 1, "scaled": 2},
        {"k": "b", "v": 2, "scaled": 4},
    ]


def test_binding_source_does_not_replace_another_querys_source(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `Scaled` and `Raw` both have a `Source` step. An unqualified bind is
    # for the query being run: `Scaled`'s `Source` becomes the file's rows
    # and `Raw` is never evaluated - its own `Source` is not touched.
    rows = _write(report.parent / "rows.csv", "v\n5\n")
    code, out, err = _eval(
        capsys, str(report), "--member", "Scaled", "--bind", f"Source={rows}"
    )
    # `[v] * Rate` on the text "5": the type error proves which rows these are.
    assert code == 2 and "step: Added" in err and "query:" not in err


def test_a_parameter_query_is_overridden_by_name(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _eval(
        capsys,
        str(report),
        "--member",
        "Scaled",
        "--bind",
        f"Raw!Source={report.parent / 'raw.csv'}",
        "--set-param",
        "Rate=10",
    )
    assert code == 0
    assert [row["scaled"] for row in _strict(out)] == [10, 20]


def test_a_whole_query_is_replaced_by_a_file(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    table = _write(report.parent / "raw_table.csv", "k,v\nz,7\n")
    code, out, err = _eval(
        capsys, str(report), "--member", "Scaled", "--bind", f"Raw={table}"
    )
    # A CSV's values are text, so `[v] * Rate` is the same type error.
    assert code == 2 and "step: Added" in err


def test_a_parameter_query_runs_for_its_value(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `2 meta [IsParameterQuery = true]`: every parameter Power BI writes.
    code, out, _ = _eval(capsys, str(report), "--member", "Rate")
    assert (code, _strict(out)) == (0, 2)


def test_after_a_parameters_record_is_dropped_value_metadata_refuses() -> None:
    members = {"P": "5 meta [IsParameterQuery = true]", "Q": "Value.Metadata(P)"}
    with pytest.raises(UnsupportedError, match="the metadata of P was not kept"):
        evaluate(members["Q"], members=members, name="Q")
    # Nothing dropped, nothing refused: the answer it always gave.
    assert evaluate("Value.Metadata(1)") == {}
    # And `meta` anywhere but a whole query is refused as before.
    with pytest.raises(UnsupportedError, match="meta"):
        evaluate("let A = 1 meta [a = 1] in A", members=members, name="Q")


def test_a_cycle_between_queries_is_reported_as_one(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _eval(capsys, str(report), "--member", "Ping")
    assert code == 2
    assert "circular reference" in err


def test_a_broken_query_nothing_names_is_never_evaluated(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # "The expression component of a section-member must not be evaluated
    # before the section member is accessed" (m-spec-sections).
    code, out, _ = _eval(capsys, str(report), "--member", "Lonely")
    assert (code, _strict(out)) == (0, 42)


def test_a_shared_name_defined_in_two_other_sections_is_an_error_when_read() -> None:
    # "Shared section members with more than one definition raise an error
    # when the shared member is accessed" (m-spec-sections).
    sections = [
        {"B": "shared B = A;", "C": "shared C = 1;"},
        {"A": "shared A = 1;"},
        {"A": 'shared A = "Hello";'},
    ]
    members = containers.members_in_scope(sections, "B")
    with pytest.raises(EvalError, match="shared member A has multiple definitions"):
        evaluate("A", members=members, name="B")
    # Unread, it is no error at all.
    assert evaluate("C", members=members, name="B") == 1


def test_a_member_of_the_referring_section_wins_over_another_sections() -> None:
    sections = [{"B": "shared B = A;", "A": "shared A = 1;"}, {"A": "shared A = 2;"}]
    members = containers.members_in_scope(sections, "B")
    assert evaluate("A", members=members, name="B") == 1


def test_queries_in_a_workbook_use_each_other(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    sys.path.insert(0, str(Path(__file__).parent))
    from test_containers import _blob, _xlsx_utf16

    book = tmp_path / "book.xlsx"
    book.write_bytes(_xlsx_utf16(_blob()))
    for name, source in (
        ("Base", '#table({"a"}, {{1}, {2}})'),
        ("Doubled", 'Table.AddColumn(Base, "b", each [a] * 2)'),
    ):
        argv = ["add", str(book), "--name", name, "--source", source, "--write"]
        assert main(argv) == 0
        capsys.readouterr()
    code, out, _ = _eval(capsys, str(book), "--member", "Doubled")
    assert code == 0
    assert _strict(out) == [{"a": 1, "b": 2}, {"a": 2, "b": 4}]
    assert pqtools.open(book).eval("Doubled") == [{"a": 1, "b": 2}, {"a": 2, "b": 4}]


# --------------------------------------------------------------------------
# Where an error was
# --------------------------------------------------------------------------


def test_an_error_names_its_step_and_the_query_it_was_in(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _eval(capsys, str(report), "--member", "UsesBroken")
    assert code == 2
    assert err.strip() == (
        "error M_EVAL_ERROR: field not found: missing (step: Filtered, query: Broken)"
    )


def test_json_errors_carry_the_step_as_a_field(
    report: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = _eval(capsys, str(report), "--member", "Broken", "--json")
    assert code == 2
    assert _strict(err) == {
        "code": "M_EVAL_ERROR",
        "message": "field not found: missing",
        "step": "Filtered",
    }


def test_the_innermost_step_is_the_one_reported() -> None:
    source = 'let A = let Inner = 1 + "x" in Inner, B = A + 1 in B'
    with pytest.raises(EvalError) as caught:
        evaluate(source)
    assert caught.value.step == "Inner"


def test_m_code_never_sees_the_step_in_the_message() -> None:
    # `try` hands the query the error's message. It is what Power Query
    # would have said, with nothing of ours appended.
    source = 'let A = error "boom", B = (try A)[Error][Message] in B'
    assert evaluate(source) == "boom"


def test_an_error_outside_any_step_names_none() -> None:
    with pytest.raises(EvalError) as caught:
        evaluate('1 + "x"')
    assert caught.value.step is None and caught.value.query is None


# --------------------------------------------------------------------------
# Output that is what it says it is
# --------------------------------------------------------------------------


def test_division_by_zero_prints_as_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `8 / 0` is #infinity in M. Printed as a bare Infinity it was output no
    # strict JSON parser accepts.
    query = _write(tmp_path / "q.pq", '[a = 8 / 0, b = -8 / 0, c = 0 / 0, d = "NaN"]')
    assert main(["eval", str(query)]) == 0
    assert _strict(capsys.readouterr().out) == {
        "a": "#infinity",
        "b": "-#infinity",
        "c": "#nan",
        "d": "NaN",
    }


@pytest.mark.parametrize(
    ("source", "says"),
    [
        ("(x) => x + 1", "the result is a function"),
        ("Table.RowCount", "the result is a function"),
        ("type table [a = number]", "the result is a type value (type table)"),
    ],
)
def test_a_result_with_no_json_form_is_named_in_ms_terms(
    source: str, says: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    query = _write(tmp_path / "q.pq", source)
    assert main(["eval", str(query)]) == 2
    err = capsys.readouterr().err
    assert says in err
    # No memory address, no dataclass dump.
    assert " at 0x" not in err and "_MType(" not in err and "_Lambda" not in err


# --------------------------------------------------------------------------
# The same, through the MCP server
# --------------------------------------------------------------------------


def _call(root: Path, name: str, **arguments: Any) -> tuple[bool, Any]:
    server = Server(IOPolicy(file_roots=(str(root),)))
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }
    )
    assert reply is not None
    result = reply["result"]
    return bool(result["isError"]), _strict(result["content"][0]["text"])


def test_mcp_eval_runs_a_query_that_uses_others(report: Path) -> None:
    failed, reply = _call(
        report.parent,
        "pq_eval",
        path="report.pq",
        member="Scaled",
        bind={"Raw!Source": "raw.csv"},
    )
    assert not failed
    assert reply["columns"] == ["k", "v", "scaled"]
    assert reply["rows"] == 2


def test_mcp_eval_of_inline_section_text_sees_its_other_members(tmp_path: Path) -> None:
    failed, reply = _call(
        tmp_path,
        "pq_eval",
        source="section S; shared A = 20; shared B = A + 1;",
        member="B",
    )
    assert (failed, reply) == (False, {"result": 21})


def test_mcp_errors_carry_the_step_and_query(report: Path) -> None:
    failed, reply = _call(
        report.parent, "pq_eval", path="report.pq", member="UsesBroken"
    )
    assert failed
    assert reply == {
        "code": "M_EVAL_ERROR",
        "message": "field not found: missing",
        "step": "Filtered",
        "query": "Broken",
    }


def test_mcp_results_are_strict_json(tmp_path: Path) -> None:
    failed, reply = _call(tmp_path, "pq_eval", source="{8 / 0, 0 / 0}")
    assert (failed, reply["result"]) == (False, ["#infinity", "#nan"])


def test_mcp_says_that_an_empty_result_has_no_known_columns(tmp_path: Path) -> None:
    # Promoting the headers of a table with no first row: no rule says what
    # the columns are, so none are reported (tests/test_empty_table_columns.py
    # covers the results whose columns ARE known).
    failed, reply = _call(
        tmp_path,
        "pq_eval",
        source='Table.PromoteHeaders(#table({"a"}, {}))',
    )
    assert not failed
    assert reply["rows"] == 0 and reply["result"] == []
    assert "columns are not known" in reply["note"]
    # A result with rows carries its columns and no such note.
    _, full = _call(tmp_path, "pq_eval", source='#table({"a"}, {{1}})')
    assert full["columns"] == ["a"] and "note" not in full
