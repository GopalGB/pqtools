"""A table with no rows keeps its columns - where they are certain.

`Table.ColumnNames(Table.SelectRows(t, each false))` was `{}`; Power Query
says the columns of `t`. `builtins/_columns.py` holds one rule per function
for the columns of an empty result, and this file holds each rule to the
implementation it describes: the same call on a table that HAS rows must
come back with exactly the columns the rule claims for the empty one. A
rule cannot drift from its function, and a rule nobody wrote an example for
fails the last test here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pqtools.builtins._columns import RULES, known_columns
from pqtools.builtins._shared import EmptyTable
from pqtools.cli import main
from pqtools.evaluate import EvalError, evaluate
from pqtools.io import IOPolicy
from pqtools.mcp_server import Server

# {T} is the table under test, {U} a second one for joins and unions.
WITH_ROWS = {
    "T": '#table({"k", "a", "b"}, {{"x", 1, 2}, {"y", 3, 4}})',
    "U": '#table({"k", "z"}, {{"x", 10}})',
    "R": '#table({"k", "r"}, {{"x", [p = 1, q = 2]}})',
    "N": '#table({"k", "n"}, {{"x", #table({"w"}, {{1}})}})',
}
NO_ROWS = {
    "T": '#table({"k", "a", "b"}, {})',
    "U": '#table({"k", "z"}, {})',
    "R": '#table({"k", "r"}, {})',
    "N": '#table({"k", "n"}, {})',
}

# One call per rule. A pair is (with rows, without) where the two are not
# the same text with a different table in it.
EXAMPLES: dict[str, str | tuple[str, str]] = {
    "#table": ('#table({"k", "a"}, {{"x", 1}})', '#table({"k", "a"}, {})'),
    "Table.AddColumn": 'Table.AddColumn({T}, "c", each [a] + 1)',
    "Table.AddIndexColumn": 'Table.AddIndexColumn({T}, "i")',
    "Table.AlternateRows": "Table.AlternateRows({T}, 0, 1, 1)",
    "Table.Buffer": "Table.Buffer({T})",
    "Table.Combine": "Table.Combine({{{T}, {U}}})",
    "Table.Distinct": "Table.Distinct({T})",
    "Table.DuplicateColumn": 'Table.DuplicateColumn({T}, "a", "a2")',
    "Table.ExpandRecordColumn": 'Table.ExpandRecordColumn({R}, "r", {{"p", "q"}})',
    "Table.ExpandTableColumn": ('Table.ExpandTableColumn({N}, "n", {{"w"}}, {{"w2"}})'),
    "Table.FillDown": 'Table.FillDown({T}, {{"a"}})',
    "Table.FillUp": 'Table.FillUp({T}, {{"a"}})',
    "Table.FindText": 'Table.FindText({T}, "x")',
    "Table.FirstN": "Table.FirstN({T}, 1)",
    "Table.FromRecords": (
        'Table.FromRecords({[k = "x", a = 1]}, {"k", "a"})',
        'Table.FromRecords({}, {"k", "a"})',
    ),
    "Table.FromRows": (
        'Table.FromRows({{"x", 1}}, {"k", "a"})',
        'Table.FromRows({}, {"k", "a"})',
    ),
    "Table.Group": (
        'Table.Group({T}, {{"k"}}, {{{{"n", each Table.RowCount(_), Int64.Type}}}})'
    ),
    "Table.LastN": "Table.LastN({T}, 1)",
    "Table.MaxN": 'Table.MaxN({T}, "a", 1)',
    "Table.MinN": 'Table.MinN({T}, "a", 1)',
    "Table.NestedJoin": (
        'Table.NestedJoin({T}, {{"k"}}, {U}, {{"k"}}, "joined", JoinKind.LeftOuter)'
    ),
    "Table.PrefixColumns": 'Table.PrefixColumns({T}, "p")',
    "Table.Range": "Table.Range({T}, 0)",
    "Table.RemoveColumns": 'Table.RemoveColumns({T}, {{"b"}})',
    "Table.RemoveFirstN": "Table.RemoveFirstN({T}, 1)",
    "Table.RemoveLastN": "Table.RemoveLastN({T}, 1)",
    "Table.RemoveMatchingRows": ('Table.RemoveMatchingRows({T}, {{[k = "zz"]}}, "k")'),
    "Table.RemoveRows": "Table.RemoveRows({T}, 0, 1)",
    "Table.RemoveRowsWithErrors": "Table.RemoveRowsWithErrors({T})",
    "Table.RenameColumns": 'Table.RenameColumns({T}, {{{{"a", "A"}}}})',
    "Table.ReorderColumns": 'Table.ReorderColumns({T}, {{"b", "k", "a"}})',
    "Table.ReplaceErrorValues": 'Table.ReplaceErrorValues({T}, {{{{"a", 0}}}})',
    "Table.ReplaceValue": (
        'Table.ReplaceValue({T}, 1, 9, Replacer.ReplaceValue, {{"a"}})'
    ),
    "Table.ReverseRows": "Table.ReverseRows({T})",
    "Table.SelectColumns": 'Table.SelectColumns({T}, {{"b", "k"}})',
    "Table.SelectRows": "Table.SelectRows({T}, each [a] > 0)",
    "Table.Skip": "Table.Skip({T}, 1)",
    "Table.Sort": 'Table.Sort({T}, {{"a"}})',
    "Table.StopFolding": "Table.StopFolding({T})",
    "Table.TransformColumnTypes": (
        'Table.TransformColumnTypes({T}, {{{{"a", type number}}}})'
    ),
    "Table.TransformColumns": ('Table.TransformColumns({T}, {{{{"a", each _ + 1}}}})'),
    "Table.Unpivot": 'Table.Unpivot({T}, {{"a", "b"}}, "attr", "val")',
    "Table.UnpivotOtherColumns": (
        'Table.UnpivotOtherColumns({T}, {{"k"}}, "attr", "val")'
    ),
}


def _both(name: str) -> tuple[str, str]:
    example = EXAMPLES[name]
    if isinstance(example, tuple):
        return example
    return example.format(**WITH_ROWS), example.format(**NO_ROWS)


@pytest.mark.parametrize("name", sorted(RULES))
def test_an_empty_result_has_the_columns_the_function_gives_a_table_with_rows(
    name: str,
) -> None:
    with_rows, without = _both(name)
    full = evaluate(with_rows)
    # The oracle has to be a real one: rows, whose keys are the columns.
    assert full and isinstance(full[0], dict), f"{name}: the example has no rows"
    empty = evaluate(without)
    assert empty == [] and isinstance(empty, EmptyTable)
    assert list(empty.columns) == list(full[0])
    assert evaluate(f"Table.ColumnNames({without})") == list(full[0])


def test_every_rule_has_an_example_and_every_example_a_rule() -> None:
    assert set(EXAMPLES) == set(RULES)


# --------------------------------------------------------------------------
# Where the columns are not certain, there are none
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        # The input's own columns are not known.
        "Table.SelectRows({}, each true)",
        # No rule for the function: promoting the headers of a table with
        # no first row is not something this package can cite.
        'Table.PromoteHeaders(#table({"a"}, {}))',
        # The function hands its argument straight back; a rule-less result
        # is not trusted to still have the argument's columns.
        'Value.RemoveMetadata(#table({"a"}, {}))',
        # An argument names a column the table does not have: Power Query
        # raises there, so there are no "right" columns to report.
        'Table.SelectColumns(#table({"a"}, {}), {"zz"})',
        'Table.RenameColumns(#table({"a"}, {}), {{"zz", "q"}})',
        'Table.RemoveColumns(#table({"a"}, {}), {"zz"})',
        # A missingField option changes what the function does.
        'Table.SelectColumns(#table({"a"}, {}), {"a"}, MissingField.Ignore)',
        # A name that would collide.
        'Table.AddColumn(#table({"a"}, {}), "a", each 1)',
        # A union needs every part's columns.
        'Table.Combine({#table({"a"}, {}), {}})',
    ],
)
def test_an_uncertain_result_is_the_plain_empty_list_it_always_was(
    source: str,
) -> None:
    result = evaluate(source)
    assert result == [] and not isinstance(result, EmptyTable)
    assert known_columns(result) is None


def test_the_columns_follow_a_whole_chain_of_steps() -> None:
    source = """let
        Source = #table({"Region", "Amount"}, {{"East", 5}}),
        Filtered = Table.SelectRows(Source, each [Amount] > 100),
        Renamed = Table.RenameColumns(Filtered, {{"Amount", "Total"}}),
        Added = Table.AddColumn(Renamed, "Share", each [Total] / 2),
        Grouped = Table.Group(Added, {"Region"}, {{"Sum", each List.Sum([Total])}}),
        Sorted = Table.Sort(Grouped, {"Sum"})
    in
        [
            names = Table.ColumnNames(Sorted),
            count = Table.ColumnCount(Added),
            has = Table.HasColumns(Added, {"Share", "Total"}),
            rows = Table.RowCount(Sorted)
        ]
    """
    assert evaluate(source) == {
        "names": ["Region", "Sum"],
        "count": 3,
        "has": True,
        "rows": 0,
    }


# --------------------------------------------------------------------------
# Reading a column of an empty table
# --------------------------------------------------------------------------


def test_a_known_column_of_an_empty_table_is_an_empty_list() -> None:
    assert evaluate('#table({"a", "b"}, {})[a]') == []


def test_a_column_the_empty_table_does_not_have_is_the_error_it_would_be() -> None:
    with pytest.raises(EvalError, match="column not found: zz"):
        evaluate('#table({"a", "b"}, {})[zz]')
    assert evaluate('#table({"a", "b"}, {})[zz]?') is None
    with pytest.raises(EvalError, match="Table.Column: column not found: zz"):
        evaluate('Table.Column(#table({"a"}, {}), "zz")')


def test_with_unknown_columns_any_name_still_reads_as_empty() -> None:
    # PIN. Nothing is known, so nothing is refused - as before.
    assert evaluate("Table.SelectRows({}, each true)[anything]") == []


# --------------------------------------------------------------------------
# What a caller sees
# --------------------------------------------------------------------------


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_csv_output_of_an_empty_table_has_its_header(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    query = _write(
        tmp_path / "q.pq",
        'Table.SelectRows(#table({"a", "b"}, {{1, 2}}), each [a] > 5)',
    )
    assert main(["eval", str(query), "--format", "csv"]) == 0
    assert capsys.readouterr().out == "a,b\n"


def test_json_output_of_an_empty_table_is_an_empty_array(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # PIN. JSON rows carry their own keys; with no rows there is nowhere to
    # put the columns, and the output stays what it was.
    query = _write(tmp_path / "q.pq", '#table({"a"}, {})')
    assert main(["eval", str(query)]) == 0
    assert json.loads(capsys.readouterr().out) == []


def _mcp(tmp_path: Path, source: str) -> Any:
    server = Server(IOPolicy(file_roots=(str(tmp_path),)))
    reply = server.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "pq_eval", "arguments": {"source": source}},
        }
    )
    assert reply is not None and not reply["result"]["isError"]
    return json.loads(reply["result"]["content"][0]["text"])


def test_mcp_reports_the_columns_of_an_empty_table(tmp_path: Path) -> None:
    reply = _mcp(tmp_path, 'Table.SelectRows(#table({"a", "b"}, {{1, 2}}), each false)')
    assert reply == {"rows": 0, "columns": ["a", "b"], "result": []}


def test_mcp_still_says_so_when_the_columns_are_not_known(tmp_path: Path) -> None:
    reply = _mcp(tmp_path, 'Table.PromoteHeaders(#table({"a"}, {}))')
    assert "columns" not in reply and "columns are not known" in reply["note"]


def test_the_support_matrix_lists_exactly_the_functions_with_a_rule() -> None:
    matrix = (Path(__file__).resolve().parent.parent / "SUPPORT-MATRIX.md").read_text(
        encoding="utf-8"
    )
    start = matrix.index("<!-- empty-table-functions -->")
    end = matrix.index("<!-- /empty-table-functions -->")
    listed = [name.strip("` ,\n") for name in matrix[start:end].split("`")[1::2]]
    assert sorted(listed) == sorted(RULES)
