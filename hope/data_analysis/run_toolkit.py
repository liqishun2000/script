"""Run from a copied/renamed directory without the original hope package."""

import importlib
import importlib.util
import sys
from pathlib import Path


def main():
    directory = Path(__file__).resolve().parent
    name = "_hopemobi_portable_toolkit"
    spec = importlib.util.spec_from_file_location(
        name, directory / "__init__.py", submodule_search_locations=[str(directory)])
    package = importlib.util.module_from_spec(spec)
    sys.modules[name] = package
    spec.loader.exec_module(package)
    return importlib.import_module(name + ".toolkit").main()


if __name__ == "__main__":
    raise SystemExit(main())
