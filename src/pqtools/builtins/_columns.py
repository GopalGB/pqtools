"""The columns of a table that has no rows.

A table here is a list of records, and an empty list has no record to take
column names from. So `Table.ColumnNames(Table.SelectRows(t, each false))`
was `{}` where Power Query says the columns of `t`: a filter that matches
nothing still has its columns.

`EmptyTable` (in `_shared`) is an empty list that carries them. This module
says which functions hand one back, and with which columns. The rule for a
function is consulted only when its result has no rows, and it answers one
question: given these arguments, what are the result's columns? Where that
is not certain - an argument names a column the table lacks, an option
changes the outcome, the input's own columns are not known - the rule says
None and the result is the plain empty list it always was. So a table's
columns are either right or absent, never guessed.

Every rule is held to the implementation it describes: the same call on a
table WITH rows must produce exactly these columns
(tests/test_empty_table_columns.py runs each rule's example both ways).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ._shared import EmptyTable

Columns = tuple[str, ...]
Rule = Callable[[list[Any]], "Columns | None"]


def known_columns(value: Any) -> Columns | None:
    """`value`'s column names, or None where it is not a table that has any."""
    if isinstance(value, EmptyTable):
        return value.columns
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return tuple(value[0])
    return None


def _names(value: Any) -> list[str] | None:
    """A column name or a list of them, as a list; None for anything else."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def _distinct(names: list[str]) -> Columns | None:
    return tuple(names) if len(set(names)) == len(names) else None


def _same(args: list[Any]) -> Columns | None:
    return known_columns(args[0]) if args else None


def _from_spec(spec: Any, rows: Any) -> Columns | None:
    """`#table(spec, rows)` / `Table.FromRows(rows, spec)` with no rows."""
    if rows != []:
        return None
    if spec is None:
        return ()
    if isinstance(spec, bool):
        return None
    if isinstance(spec, int):
        return tuple(f"Column{index + 1}" for index in range(spec))
    names = _names(spec)
    if names is None:
        fields = getattr(spec, "field_names", None)
        names = list(fields) if fields else None
    return None if names is None else _distinct(names)


def _hash_table(args: list[Any]) -> Columns | None:
    return _from_spec(args[0], args[1]) if len(args) == 2 else None


def _from_rows(args: list[Any]) -> Columns | None:
    if not 1 <= len(args) <= 2:
        return None
    return _from_spec(args[1] if len(args) == 2 else None, args[0])


def _from_records(args: list[Any]) -> Columns | None:
    if not args or args[0] != [] or len(args) > 2:
        return None
    return _from_spec(args[1] if len(args) == 2 else None, [])


def _select_columns(args: list[Any]) -> Columns | None:
    columns, names = _same(args), _names(args[1]) if len(args) == 2 else None
    if columns is None or names is None or not set(names) <= set(columns):
        return None
    return _distinct(names)


def _remove_columns(args: list[Any]) -> Columns | None:
    columns, names = _same(args), _names(args[1]) if len(args) == 2 else None
    if columns is None or names is None or not set(names) <= set(columns):
        return None
    return tuple(name for name in columns if name not in names)


def _rename_columns(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) != 2 or not isinstance(args[1], list):
        return None
    pairs = args[1]
    if len(pairs) == 2 and all(isinstance(item, str) for item in pairs):
        pairs = [pairs]
    renames: dict[str, str] = {}
    for pair in pairs:
        names = _names(pair)
        if names is None or len(names) != 2 or names[0] in renames:
            return None
        renames[names[0]] = names[1]
    if not set(renames) <= set(columns):
        return None
    return _distinct([renames.get(name, name) for name in columns])


def _reorder_columns(args: list[Any]) -> Columns | None:
    columns, order = _same(args), _names(args[1]) if len(args) == 2 else None
    if columns is None or order is None or sorted(order) != sorted(columns):
        return None
    return _distinct(order)


def _append_column(position: int) -> Rule:
    def rule(args: list[Any]) -> Columns | None:
        columns = _same(args)
        if columns is None or len(args) <= position:
            return None
        name = args[position]
        if not isinstance(name, str) or name in columns:
            return None
        return (*columns, name)

    return rule


def _duplicate_column(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) < 3 or args[1] not in columns:
        return None
    return _append_column(2)(args)


def _transform_columns(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) != 2 or not isinstance(args[1], list):
        return None
    operations = args[1]
    if operations and isinstance(operations[0], str):
        operations = [operations]
    for operation in operations:
        if not isinstance(operation, list) or not operation:
            return None
        if operation[0] not in columns:
            return None
    return columns


def _group(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) < 3 or not isinstance(args[2], list):
        return None
    keys = _names(args[1])
    if keys is None or not set(keys) <= set(columns):
        return None
    aggregations = args[2]
    if aggregations and isinstance(aggregations[0], str):
        aggregations = [aggregations]
    added: list[str] = []
    for aggregation in aggregations:
        if not isinstance(aggregation, list) or not aggregation:
            return None
        if not isinstance(aggregation[0], str):
            return None
        added.append(aggregation[0])
    return _distinct([*keys, *added])


def _nested_join(args: list[Any]) -> Columns | None:
    return _append_column(4)(args) if len(args) >= 5 else None


def _expand(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or not 3 <= len(args) <= 4 or args[1] not in columns:
        return None
    names = _names(args[2])
    if len(args) == 4 and args[3] is not None:
        new_names = _names(args[3])
        if new_names is None or names is None or len(new_names) != len(names):
            return None
        names = new_names
    if names is None:
        return None
    at = columns.index(args[1])
    return _distinct([*columns[:at], *names, *columns[at + 1 :]])


def _combine(args: list[Any]) -> Columns | None:
    if len(args) != 1 or not isinstance(args[0], list) or not args[0]:
        return None
    union: list[str] = []
    for table in args[0]:
        columns = known_columns(table)
        if columns is None:
            return None
        union.extend(name for name in columns if name not in union)
    return tuple(union)


def _prefix_columns(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) != 2 or not isinstance(args[1], str):
        return None
    return tuple(f"{args[1]}.{name}" for name in columns)


def _unpivot_other(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) != 4:
        return None
    kept = _names(args[1])
    if kept is None or not set(kept) <= set(columns):
        return None
    if not all(isinstance(name, str) for name in args[2:]):
        return None
    return _distinct([*(name for name in columns if name in kept), *args[2:]])


def _unpivot(args: list[Any]) -> Columns | None:
    columns = _same(args)
    if columns is None or len(args) != 4:
        return None
    turned = _names(args[1])
    if turned is None or not set(turned) <= set(columns):
        return None
    if not all(isinstance(name, str) for name in args[2:]):
        return None
    return _distinct([*(name for name in columns if name not in turned), *args[2:]])


# Functions whose result has the columns of their first argument: they drop,
# keep, reorder or rewrite rows and leave the shape alone.
_SAME_COLUMNS = (
    "Table.AlternateRows",
    "Table.Buffer",
    "Table.Distinct",
    "Table.FillDown",
    "Table.FillUp",
    "Table.FindText",
    "Table.FirstN",
    "Table.LastN",
    "Table.MaxN",
    "Table.MinN",
    "Table.Range",
    "Table.RemoveFirstN",
    "Table.RemoveLastN",
    "Table.RemoveMatchingRows",
    "Table.RemoveRows",
    "Table.RemoveRowsWithErrors",
    "Table.ReplaceErrorValues",
    "Table.ReplaceValue",
    "Table.ReverseRows",
    "Table.SelectRows",
    "Table.Skip",
    "Table.Sort",
    "Table.StopFolding",
    "Table.TransformColumnTypes",
)

RULES: dict[str, Rule] = {
    **dict.fromkeys(_SAME_COLUMNS, _same),
    "#table": _hash_table,
    "Table.AddColumn": _append_column(1),
    "Table.AddIndexColumn": _append_column(1),
    "Table.Combine": _combine,
    "Table.DuplicateColumn": _duplicate_column,
    "Table.ExpandRecordColumn": _expand,
    "Table.ExpandTableColumn": _expand,
    "Table.FromRecords": _from_records,
    "Table.FromRows": _from_rows,
    "Table.Group": _group,
    "Table.NestedJoin": _nested_join,
    "Table.PrefixColumns": _prefix_columns,
    "Table.RemoveColumns": _remove_columns,
    "Table.RenameColumns": _rename_columns,
    "Table.ReorderColumns": _reorder_columns,
    "Table.SelectColumns": _select_columns,
    "Table.TransformColumns": _transform_columns,
    "Table.Unpivot": _unpivot,
    "Table.UnpivotOtherColumns": _unpivot_other,
}


def empty_result(rule: Rule | None, args: list[Any], result: list[Any]) -> list[Any]:
    """What a function's empty `result` should be, given its `rule`.

    With no rule, or a rule that cannot say, the result carries no columns -
    including when the function handed its own argument straight back, which
    is why an `EmptyTable` coming out of an unruled function is replaced by
    a plain list rather than trusted.
    """
    columns = rule(args) if rule is not None else None
    if columns is not None:
        return EmptyTable(columns)
    return [] if isinstance(result, EmptyTable) else result
