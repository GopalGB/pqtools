"""The queries of a Power BI project (.pbip), read from its TMDL files.

The format is Microsoft's, and every shape below is one its own page gives:
learn.microsoft.com/en-us/analysis-services/tmdl/tmdl-overview. The reader
before this one matched a single layout that page does not show - `source =`
followed by a line of three backticks - so a partition written the way the
page writes them, indented and with no backticks, yielded nothing, and
`expression` objects (every parameter and function) were never looked at.

Checked with `src/` stashed: the previous reader's pattern finds nothing in
`OVERVIEW_EXAMPLE`, the page's own first example. Two tests are marked PIN;
they hold what must stay as it was.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import pqtools
from pqtools.cli import main
from pqtools.containers import (
    ContainerError,
    TmdlQuery,
    pbip_queries,
    read_sections,
    tmdl_queries,
)
from pqtools.io import IOPolicy
from pqtools.mcp_server import Server

# The page's opening example, with the two `…` it elides filled in.
OVERVIEW_EXAMPLE = """\
model Model
    culture: en-US

table Sales

    partition 'Sales-Partition' = m
        mode: import
        source =
            let
                Source = Sql.Database(Server, Database)
            in
                Source

    measure 'Sales Amount' = SUMX('Sales', 'Sales'[Quantity] * 'Sales'[Net Price])
        formatString: $ #,##0

    column 'Product Key'
        dataType: int64
        isHidden
        sourceColumn: ProductKey
        summarizeBy: None

role Role_Store1
    modelPermission: read

    tablePermission Store = 'Store'[Store Code] IN {1,10,20,30}

expression Server = "localhost" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]

expression Database = "Contoso" meta [IsParameterQuery=true, Type="Text", IsParameterQueryRequired=true]
"""  # noqa: E501 - the parameter lines are the page's, unwrapped


def test_the_pages_own_example_yields_its_partition_and_both_parameters() -> None:
    assert tmdl_queries(OVERVIEW_EXAMPLE) == [
        TmdlQuery(
            "partition",
            "Sales",
            "Sales-Partition",
            "let\n    Source = Sql.Database(Server, Database)\nin\n    Source",
        ),
        TmdlQuery(
            "expression",
            None,
            "Server",
            '"localhost" meta [IsParameterQuery=true, Type="Text", '
            "IsParameterQueryRequired=true]",
        ),
        TmdlQuery(
            "expression",
            None,
            "Database",
            '"Contoso" meta [IsParameterQuery=true, Type="Text", '
            "IsParameterQueryRequired=true]",
        ),
    ]


def test_backticks_after_the_equals_are_read_verbatim_to_the_closing_ones() -> None:
    # "The end delimiter determines the expression left boundary."
    text = (
        "table Table1\n"
        "\n"
        "    partition partition1 = m\n"
        "        mode: import\n"
        "        source = ```\n"
        "            let\n"
        "                A = 1\n"
        "\n"
        "            in\n"
        "                A\n"
        "            ```\n"
    )
    (query,) = tmdl_queries(text)
    assert query.source == "let\n    A = 1\n\nin\n    A"


def test_a_multi_line_expression_ends_where_the_objects_properties_begin() -> None:
    # A function query: its body two levels in, then `lineageTag` one level
    # in, which is a property again and not M.
    text = (
        "expression fnDouble =\n"
        "\t\t(x as number) as number =>\n"
        "\t\t    x * 2\n"
        "\tlineageTag: 3\n"
        "\n"
        "\tannotation PBI_ResultType = Function\n"
    )
    (query,) = tmdl_queries(text)
    assert query == TmdlQuery(
        "expression", None, "fnDouble", "(x as number) as number =>\n    x * 2"
    )


def test_blank_lines_inside_an_expression_stay_and_trailing_ones_go() -> None:
    # "Vertical whitespaces ... are allowed and are considered part of the
    # expression. Trailing blank lines and whitespaces are removed."
    text = (
        "table T\n"
        "\tpartition T = m\n"
        "\t\tsource =\n"
        "\t\t\tlet\n"
        "\n"
        "\t\t\t    A = 1\n"
        "\t\t\tin\n"
        "\t\t\t    A\n"
        "\n"
        "\n"
        "\tannotation PBI_ResultType = Table\n"
    )
    (query,) = tmdl_queries(text)
    assert query.source == "let\n\n    A = 1\nin\n    A"


def test_a_quoted_name_is_unquoted_and_its_doubled_quote_is_one() -> None:
    text = "expression 'Bob''s rate.2024' = 5\n"
    (query,) = tmdl_queries(text)
    assert (query.name, query.source) == ("Bob's rate.2024", "5")


def test_only_m_partitions_are_queries() -> None:
    text = (
        "table Dates\n"
        "\tpartition Dates = calculated\n"
        "\t\tmode: import\n"
        "\t\tsource = CALENDAR(DATE(2024,1,1), DATE(2024,12,31))\n"
        "table Lake\n"
        "\tpartition Lake = entity\n"
        "\t\tmode: directLake\n"
    )
    assert tmdl_queries(text) == []


def test_a_declaration_word_inside_fenced_dax_is_not_a_declaration() -> None:
    # "TMDL indentation rules aren't applied" between backticks, so a line
    # there can sit at the margin and begin with any word at all.
    text = (
        "table T\n"
        "\tmeasure M = ```\n"
        "\t\t\tSUM(x)\n"
        "expression Fake = 1\n"
        "\t\t\t```\n"
        "\tpartition T = m\n"
        "\t\tsource = 7\n"
    )
    assert [(query.name, query.source) for query in tmdl_queries(text)] == [("T", "7")]


def test_an_unclosed_fence_is_refused_not_read_to_the_end_of_the_file() -> None:
    text = "expression X = ```\n\t\tlet A = 1 in A\n"
    with pytest.raises(ContainerError, match="not closed"):
        tmdl_queries(text)


def test_backticks_on_their_own_line_still_read() -> None:
    # PIN. The one layout the previous reader accepted; files written for
    # it keep working.
    text = (
        "table Sales\n"
        "\tpartition Sales = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\t```\n"
        "\t\t\tlet\n"
        "\t\t\t    Source = 1\n"
        "\t\t\tin\n"
        "\t\t\t    Source\n"
        "\t\t\t```\n"
    )
    (query,) = tmdl_queries(text)
    assert query.source == "let\n    Source = 1\nin\n    Source"


# --------------------------------------------------------------------------
# A whole project
# --------------------------------------------------------------------------


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project as Power BI Desktop lays one out, tabs and all."""
    definition = tmp_path / "Sales.SemanticModel" / "definition"
    (definition / "tables").mkdir(parents=True)
    (tmp_path / "Sales.pbip").write_text("{}", encoding="utf-8")
    (tmp_path / "raw.csv").write_text("k;v\na;1\nb;2\n", encoding="utf-8")
    (definition / "expressions.tmdl").write_text(
        'expression Rate = 2 meta [IsParameterQuery=true, Type="Number", '
        "IsParameterQueryRequired=true]\n"
        "\tlineageTag: 2\n"
        "\tqueryGroup: Parameters\n"
        "\n"
        "expression fnDouble =\n"
        "\t\t(x as number) as number =>\n"
        "\t\t    x * 2\n"
        "\tlineageTag: 3\n",
        encoding="utf-8",
    )
    (definition / "tables" / "Raw.tmdl").write_text(
        "table Raw\n"
        "\tlineageTag: 1\n"
        "\n"
        "\tcolumn k\n"
        "\t\tdataType: string\n"
        "\n"
        "\tpartition Raw = m\n"
        "\t\tmode: import\n"
        "\t\tsource =\n"
        "\t\t\tlet\n"
        '\t\t\t    Source = Csv.Document(File.Contents("C:\\data\\raw.csv"), '
        '[Delimiter=";"]),\n'
        "\t\t\t    Promoted = Table.PromoteHeaders(Source),\n"
        "\t\t\t    Typed = Table.TransformColumnTypes(Promoted, "
        '{{"v", type number}})\n'
        "\t\t\tin\n"
        "\t\t\t    Typed\n"
        "\n"
        "\tannotation PBI_ResultType = Table\n",
        encoding="utf-8",
    )
    (definition / "tables" / "Scaled Sales.tmdl").write_text(
        "table 'Scaled Sales'\n"
        "\n"
        "\tpartition 'Scaled Sales-1f0c' = m\n"
        "\t\tmode: import\n"
        "\t\tsource = ```\n"
        "\t\t\t\tlet\n"
        "\t\t\t\t    Source = Raw,\n"
        '\t\t\t\t    Added = Table.AddColumn(Source, "scaled", '
        "each fnDouble([v]) * Rate)\n"
        "\t\t\t\tin\n"
        "\t\t\t\t    Added\n"
        "\t\t\t\t```\n",
        encoding="utf-8",
    )
    return tmp_path / "Sales.pbip"


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_tables_query_goes_by_the_tables_name(project: Path) -> None:
    # The partition is `Scaled Sales-1f0c`; the query Power BI shows, and
    # the name another query would use for it, is the table's.
    assert list(pbip_queries(project)) == ["Rate", "fnDouble", "Raw", "Scaled Sales"]


def test_list_names_every_query_of_a_project(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "list", str(project), "--json")
    assert code == 0
    assert [item["name"] for item in json.loads(out)] == [
        "Rate",
        "fnDouble",
        "Raw",
        "Scaled Sales",
    ]


def test_show_prints_one_query_of_a_project(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, "show", str(project), "--member", "fnDouble")
    assert (code, out.strip()) == (0, "(x as number) as number =>\n    x * 2")


def test_a_table_uses_another_table_a_function_and_a_parameter(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(
        capsys,
        "eval",
        str(project),
        "--member",
        "Scaled Sales",
        "--bind",
        f"Raw!Source={project.parent / 'raw.csv'}",
        "--set-param",
        "Rate=10",
    )
    assert code == 0
    assert json.loads(out) == [
        {"k": "a", "v": 1, "scaled": 20},
        {"k": "b", "v": 2, "scaled": 40},
    ]


def test_the_python_handle_sees_the_same_queries(project: Path) -> None:
    handle = pqtools.open(project)
    assert handle.queries == ["Rate", "fnDouble", "Raw", "Scaled Sales"]
    assert handle.eval("Rate") == 2


def test_check_does_not_call_another_query_an_unresolved_reference(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `Raw`, `fnDouble` and `Rate` are queries of the project. Linting one
    # file at a time, each use of them was an M005 warning.
    code, out, _ = _run(capsys, "check", str(project), "--json")
    assert code == 0
    assert [item for item in json.loads(out) if item["code"] == "M005"] == []


def test_check_still_reports_a_name_nothing_defines(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # PIN, and the control for the test above: the rule is not switched off.
    table = project.parent / "Sales.SemanticModel" / "definition" / "tables"
    (table / "Typo.tmdl").write_text(
        "table Typo\n\tpartition Typo = m\n\t\tsource = let A = Raww in A\n",
        encoding="utf-8",
    )
    code, out, _ = _run(capsys, "check", str(project), "--json")
    unresolved = [item for item in json.loads(out) if item["code"] == "M005"]
    assert [item["message"] for item in unresolved] == [
        "unresolved unqualified reference: Raww"
    ]


def test_each_query_of_a_project_is_a_section_for_check(project: Path) -> None:
    by_path = {Path(section.path).name: section for section in read_sections(project)}
    # expressions.tmdl holds two, so each carries its name.
    assert set(by_path) == {
        "expressions.tmdl#Rate",
        "expressions.tmdl#fnDouble",
        "Raw.tmdl",
        "Scaled Sales.tmdl",
    }
    assert by_path["Scaled Sales.tmdl"].source.startswith("let\n    Source = Raw,")


def test_a_table_with_several_m_partitions_lists_each_by_its_own_name(
    tmp_path: Path,
) -> None:
    (tmp_path / "t.tmdl").write_text(
        "table Orders\n"
        "\tpartition Orders-2023 = m\n\t\tsource = 2023\n"
        "\tpartition Orders-2024 = m\n\t\tsource = 2024\n",
        encoding="utf-8",
    )
    assert pbip_queries(tmp_path) == {"Orders-2023": "2023", "Orders-2024": "2024"}


def test_two_queries_with_one_name_are_refused(tmp_path: Path) -> None:
    (tmp_path / "a.tmdl").write_text("expression Sales = 1\n", encoding="utf-8")
    (tmp_path / "b.tmdl").write_text(
        "table Sales\n\tpartition Sales = m\n\t\tsource = 2\n", encoding="utf-8"
    )
    with pytest.raises(ContainerError, match="two queries are named 'Sales'"):
        pbip_queries(tmp_path)


def test_a_name_with_m_escape_characters_survives_the_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # `#(` starts an escape inside an M quoted identifier, and `"` ends one.
    (tmp_path / "e.tmdl").write_text(
        "expression 'Net #(2024) \"final\"' = 41 + 1\n", encoding="utf-8"
    )
    name = 'Net #(2024) "final"'
    assert list(pbip_queries(tmp_path)) == [name]
    code, out, _ = _run(capsys, "eval", str(tmp_path), "--member", name)
    assert (code, json.loads(out)) == (0, 42)


def test_the_mcp_server_lists_and_runs_a_projects_queries(project: Path) -> None:
    server = Server(IOPolicy(file_roots=(str(project.parent),)))

    def call(name: str, **arguments: Any) -> Any:
        reply = server.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }
        )
        assert reply is not None and not reply["result"]["isError"], reply
        return json.loads(reply["result"]["content"][0]["text"])

    listed = call("pq_list_queries", path="Sales.pbip")
    assert [item["name"] for item in listed] == [
        "Rate",
        "fnDouble",
        "Raw",
        "Scaled Sales",
    ]
    reply = call(
        "pq_eval",
        path="Sales.pbip",
        member="Scaled Sales",
        bind={"Raw!Source": "raw.csv"},
    )
    assert reply["columns"] == ["k", "v", "scaled"] and reply["rows"] == 2
