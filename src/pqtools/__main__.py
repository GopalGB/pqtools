"""`python -m pqtools` - the same as the `pq` command."""

from .cli import main

# Guarded although `-m` always runs it as __main__: tooling that imports every
# module of the package (pkgutil.walk_packages, docs builders) must not start
# a CLI as a side effect of an import.
if __name__ == "__main__":
    raise SystemExit(main())
