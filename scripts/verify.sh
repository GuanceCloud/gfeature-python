#!/bin/sh
set -eu

cd "$(dirname "$0")/.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
python3 -m venv "$work/venv"
python="$work/venv/bin/python"
"$python" -m pip install --disable-pip-version-check '.[test]'
"$python" -m pytest -p no:cacheprovider tests
"$python" -m mypy --config-file pyproject.toml --cache-dir "$work/mypy" src/gfeature
"$python" -m build --outdir "$work/dist"
"$python" scripts/check_wheel.py "$work/dist"
