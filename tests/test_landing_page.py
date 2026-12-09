"""docs/index.html (the GitHub Pages site) must say only what is true.

The README drifted once because nothing checked its prose; a landing page is
the same risk with a wider audience. Everything on it that the code can
contradict is checked here:

- the coverage figures are the ones SUPPORT-MATRIX.md states (which
  test_support_matrix.py in turn checks against the live registry), and the
  headline percentage is computed from the live registry;
- the version in its structured data is the version being released;
- the FAQ structured data says what the visible FAQ says - search engines
  penalise a mismatch, and a reader would be misled by one;
- every table in the "applied steps" demo is what pqtools really prints for
  the demo query cut off at that step, and every step's M is what the
  formatter really produces;
- every local file it links to exists.
"""

from __future__ import annotations

import html
import json
import re
import textwrap
import tomllib
from pathlib import Path

import pytest

from pqtools import cli, format_source
from pqtools.catalog import DOCUMENTED
from pqtools.evaluate import BUILTINS

_ROOT = Path(__file__).resolve().parent.parent
_DOCS = _ROOT / "docs"
_PAGE = (_DOCS / "index.html").read_text(encoding="utf-8")
_MATRIX = (_ROOT / "SUPPORT-MATRIX.md").read_text(encoding="utf-8")
_DEMO = _ROOT / "tests" / "fixtures" / "realworld" / "02_group_and_aggregate"


def _matrix_number(label: str) -> int:
    pattern = re.compile(
        r"^\|\s*" + re.escape(label) + r"\s*\|\s*([\d,]+)\s*\|", re.MULTILINE
    )
    match = pattern.search(_MATRIX)
    assert match is not None, f"SUPPORT-MATRIX.md has no row labelled {label!r}"
    return int(match.group(1).replace(",", ""))


def _text(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", fragment)).split())


_CLAIMS = re.findall(r'<span data-matrix="([^"]+)">([\d,]+)</span>', _PAGE)


def test_the_page_states_coverage_figures() -> None:
    # Positive control for the parametrised test below: if the markup changed
    # shape and the regex found nothing, that test would pass vacuously.
    assert len(_CLAIMS) >= 5


@pytest.mark.parametrize(("label", "stated"), _CLAIMS)
def test_a_coverage_figure_matches_the_support_matrix(label: str, stated: str) -> None:
    label = html.unescape(label)
    assert int(stated.replace(",", "")) == _matrix_number(label), (
        f"docs/index.html says {stated} for {label!r}; SUPPORT-MATRIX.md says "
        f"{_matrix_number(label)}. The matrix is the authoritative one."
    )


def test_the_headline_percentage_is_the_live_share_of_names() -> None:
    match = re.search(r'<span id="names-pct">(\d+)</span>%', _PAGE)
    assert match is not None
    registered = len(set(DOCUMENTED) & set(BUILTINS))
    assert int(match.group(1)) == round(100 * registered / len(DOCUMENTED))
    # The sentence must keep saying what the number counts.
    assert "That is a count of names." in _PAGE


def test_the_structured_data_names_this_release() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    blocks = re.findall(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>', _PAGE, re.S
    )
    data = [json.loads(block) for block in blocks]
    (app,) = [item for item in data if item["@type"] == "SoftwareApplication"]
    assert app["softwareVersion"] == project["project"]["version"]


def test_the_faq_structured_data_matches_the_visible_faq() -> None:
    visible = [
        (_text(question), _text(answer))
        for question, answer in re.findall(
            r"<div><dt>(.*?)</dt><dd>(.*?)</dd></div>", _PAGE, re.S
        )
    ]
    block = re.search(
        r'<script type="application/ld\+json" id="faq-ld">(.*?)</script>', _PAGE, re.S
    )
    assert block is not None
    stated = [
        (_text(item["name"]), _text(item["acceptedAnswer"]["text"]))
        for item in json.loads(block.group(1))["mainEntity"]
    ]
    assert visible and stated == visible


def _steps() -> list[dict[str, object]]:
    block = re.search(
        r'<script type="application/json" id="steps-data">(.*?)</script>', _PAGE, re.S
    )
    assert block is not None
    return json.loads(block.group(1).replace("<\\/", "</"))


def test_every_demo_step_is_in_the_formatted_query() -> None:
    formatted = format_source((_DEMO / "query.pq").read_text(encoding="utf-8"))
    steps = _steps()
    assert [step["name"] for step in steps] == [
        "Source",
        "Promoted Headers",
        "Changed Type",
        "Grouped Rows",
    ]
    for step in steps:
        assert textwrap.indent(str(step["m"]), "    ") in formatted, step["name"]


@pytest.mark.parametrize("index", range(4))
def test_a_demo_table_is_what_pqtools_prints_at_that_step(
    index: int, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    step = _steps()[index]
    name = str(step["name"])
    reference = name if name == "Source" else f'#"{name}"'
    source = (_DEMO / "query.pq").read_text(encoding="utf-8").rstrip()
    body, _, _ = source.rpartition("\n")
    query = tmp_path / "query.pq"
    query.write_text(f"{body}\n    {reference}\n", encoding="utf-8")
    code = cli.main(
        [
            "eval",
            str(query),
            "--bind",
            f"Source={_DEMO / 'transactions.csv'}",
            "--format",
            "csv",
        ]
    )
    assert code == 0
    printed = capsys.readouterr().out.replace("\r\n", "\n").strip()
    assert printed == step["csv"], f"the {name} table is not pqtools' output"
    header = printed.splitlines()[0].split(",")
    assert len(step["types"]) == len(header)  # type: ignore[arg-type]


def test_every_local_link_on_the_page_exists() -> None:
    targets = re.findall(r'(?:src|href)="([^"#:]+)"', _PAGE)
    local = [target for target in targets if not target.startswith("//")]
    assert local, "the page should reference its own assets"
    missing = [target for target in local if not (_DOCS / target).resolve().exists()]
    assert not missing, missing
