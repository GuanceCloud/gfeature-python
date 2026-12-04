#!/usr/bin/env python3
import sys
import zipfile
from pathlib import Path

wheels = list(Path(sys.argv[1]).glob("*.whl"))
if len(wheels) != 1:
    raise SystemExit(f"expected one wheel, found {len(wheels)}")
with zipfile.ZipFile(wheels[0]) as wheel:
    if "gfeature_otel.py" not in wheel.namelist():
        raise SystemExit("wheel is missing the DataWay metrics helper")
    if "gfeature/py.typed" not in wheel.namelist():
        raise SystemExit("wheel is missing gfeature/py.typed")
