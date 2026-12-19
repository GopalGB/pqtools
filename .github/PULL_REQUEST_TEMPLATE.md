## What changes

## Why

## How it was checked

<!--
The block in CONTRIBUTING.md, run twice. For a new or changed M function:
the Microsoft reference page it follows, and a test that failed before the
change. A name, arity or enum value needs its citation, not an exception in
a gate.
-->

- [ ] `pytest -q`, `mypy src`, `ruff check .`, `ruff format --check .`
- [ ] CHANGELOG.md says what a user will notice
- [ ] SUPPORT-MATRIX.md still tells the truth
