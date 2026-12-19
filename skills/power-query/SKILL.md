---
name: power-query
description: Write, run, lint, format and debug Power Query M - the language of Power BI, Excel Get & Transform and Microsoft Fabric dataflows - with pqtools, instead of guessing. Use when the user shares M code or a .pq/.m file, asks about an Advanced Editor query, wants to test or fix a transformation, or wants to see, check or run the queries inside a .pbix, .pbit or .xlsx file or a .pbip project.
---

# Power Query M with pqtools

pqtools runs Power Query M locally in Python - no Power BI, no Excel. It lints
with Microsoft's own parser, formats with Microsoft's own formatter, and
evaluates the transformation chain in its own evaluator, which follows
Microsoft's documentation for each function it implements. When it reaches
something it does not implement, it stops with a typed error instead of
approximating. Its results are not certified equal to Power Query's; the
project's SUPPORT-MATRIX.md lists the known differences. Use it to check M
before the user pastes it into Power BI.

## Tools

With the pqtools MCP server connected, call the tools. Otherwise run the CLI
(`pip install pqtools`, or `uvx pqtools ...`, Node.js 22+ on PATH).

| Task | MCP tool | CLI |
|---|---|---|
| Lint | `pq_check` | `pq check query.pq` |
| Format | `pq_format` | `pq format query.pq` (diff; `--write` saves) |
| Run | `pq_eval` | `pq eval query.pq --bind Source=data.csv` |
| Rename a step safely | `pq_rename` | `pq rename query.pq --old A --new B` |
| Queries in a .pbix/.xlsx | `pq_list_queries` | `pq list report.pbix` |
| One query's M | `pq_show_query` | `pq show report.pbix --member Sales` |
| Is a function supported? / what does M004 mean? | `pq_explain` | `pq explain Table.Pivot` |
| Which connectors does it use? | `pq_dependencies` | `pq dependencies query.pq` |

## Workflow

1. **Write or edit the M.**
2. **`pq_check`** - fix every `error`; read every `warning` (each carries a `fix`).
3. **`pq_eval`** on small sample data. If the query reads a file from the
   author's machine (`C:\Users\...`), `bind` that step - usually `Source` - to
   a local file. A step written `Csv.Document(...)` keeps its own delimiter
   and encoding and reads your file instead, so use an ordinary CSV with its
   header row and leave the query's `Table.PromoteHeaders` alone. Any other
   step (a database, SharePoint) is replaced whole and never run: a CSV
   becomes its table, named by the header row, every value text.
4. **`pq_format`**, then show the user the formatted query and the result.

For a .pbix/.xlsx or a .pbip project: `pq_list_queries` first, then `pq_show_query` or `pq_eval`
with `member` set to a listed name. A query may use the file's other queries
(parameters, functions, staging queries); they run only if it does. To feed
data into one of those, name its step as `"Staging!Source"` in `bind`; to
change a parameter, set it by name in `params`.

## Power BI projects (.pbip)

A project keeps its model as text files, so the M can be read, run and
edited where it is - nothing is uploaded and Power BI need not be open.

- **Where the M is.** `<Name>.SemanticModel/definition/tables/<Table>.tmdl`
  holds each loaded query as `partition ... = m` with a `source =` property.
  `definition/expressions.tmdl` holds parameters, functions and queries that
  are not loaded, each as `expression <Name> = ...`. An older project keeps
  all of it in one `model.bim` instead.
- **A query's name** is its table's name, or its expression's name. That is
  the name another query uses for it, and the `member` to pass.
- **What to pass as `path`:** the `.pbip`, the model folder, or one `.tmdl`
  file. `pq_list_queries` on the `.pbip` shows every query; `pq_eval` with
  `member` runs one, with the rest of the model in scope; `pq_check` on the
  `.tmdl` you just edited lints that file and knows the model's other names.
- **Editing M inside a `.tmdl`.** Keep every line of the expression indented
  deeper than its `source =` line, with tabs as the file uses them: the
  expression ends at the first line indented less. Leave `lineageTag`,
  `annotation` and the other lines alone unless asked. pqtools never writes
  to a project - you edit the text file, then check it.
- A `.pbip` whose report uses a model in a Fabric workspace has no M on disk;
  pqtools says so rather than read some other model in the folder.

## M that models often get wrong

- **A query is `let` steps, then `in`.** Steps are separated by commas, the
  last step has none, and `in` names the step to return.
- **Step names with spaces are quoted:** `#"Grouped Rows"`.
- **`Csv.Document` does not promote headers.** It returns `Column1..ColumnN`;
  `Table.PromoteHeaders` is a separate step, exactly as in Power Query.
- **`each [Amount]` means `(_) => _[Amount]`.** `_` is the current row - or,
  inside a `Table.Group` aggregation, the group's table, so `[Amount]` there is
  a *list* and `List.Sum([Amount])` is the group total.
- **Comparison is `=` and `<>`**, not `==`/`!=`; logic is `and`/`or`/`not`;
  text joins with `&`.
- **Indexing:** list items with braces, `{10, 20, 30}{1}` is `20`; record
  fields with brackets, `r[a]`, and `r[a]?` is `null` instead of an error
  when the field is missing. `{1..5}` is a list of 1 to 5.
- **Types:** `Table.TransformColumnTypes(t, {{"Amount", type number},
  {"Qty", Int64.Type}, {"Day", type date}})`. A blank CSV cell is the empty
  text `""`, which does not convert to a number - replace it first:
  `Table.ReplaceValue(t, "", null, Replacer.ReplaceValue, {"Amount"})`.
- **Group:** `Table.Group(t, {"Region"}, {{"Total", each List.Sum([Amount]),
  type number}, {"Rows", each Table.RowCount(_), Int64.Type}})`.
- **Join:** `Table.NestedJoin(A, {"k"}, B, {"k"}, "B", JoinKind.LeftOuter)`,
  then `Table.ExpandTableColumn(joined, "B", {"w"})` to bring columns across.
- **Errors and nulls:** `try Number.From(x) otherwise null`; `x ?? 0`.
- **Dates are values, not text:** `#date(2024, 1, 31)`; filter with
  `each [Day] >= #date(2024, 1, 1)`. `Date.AddMonths(#date(2024, 1, 31), 1)`
  is `2024-02-29`.

## When pqtools refuses

pqtools is built to stop rather than guess. Read the error code:

- **`M_PARSE_ERROR`** - the M does not parse in Power Query either. Fix it.
- **`M_EVAL_ERROR`** - a step failed (missing column, wrong type, an `error`
  raised). The reply's `step` is the step it was in, and `query` the other
  query if it was not the one you ran. Fix the query.
- **`M_EVAL_UNSUPPORTED`** - pqtools stopped. The name may be unknown (often a
  typo such as `Table.SelectRow`), the call may have an argument count the
  function does not take, or the construct needs Microsoft's engine or an
  outside system. Run `pq_explain` on the name in the message. A typo or a
  wrong argument count is a bug in the query: fix it. A deliberate refusal is
  not: tell the user it was not checked locally, do not rewrite the query to
  dodge it, and do not guess its output.
- **`M_IO_BLOCKED`** - the query reaches a file, the network or a database it
  was not allowed to. `bind` a local file for that step, or ask the user;
  never assume access.

Do not invent function names, arities or enum values. If unsure whether a
function exists or is supported, call `pq_explain` - it answers from
Microsoft's documented function list.
