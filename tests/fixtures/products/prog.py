#!/usr/bin/env python3
"""The test program for declared products.  Stdlib only.

Writes ``out.txt`` into ``$EXPERIMENT_RUN_DIR`` according to ``--mode``:

* ``write``   write it, exit 0
* ``nowrite`` exit 0 without it (a timeout treated as data)
* ``hang``    write it, then sleep until killed
* ``gate``    write the contents of ``--content``, then wait for ``--gate`` to exist

``--marker-dir`` gets an empty file per run at start, named after the input, so
a test can count which tasks ran.
"""

import argparse
import os
import time
from pathlib import Path


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--mode", required=True)
    p.add_argument("--content", type=Path)
    p.add_argument("--gate", type=Path)
    p.add_argument("--marker-dir", type=Path)
    p.add_argument("input", type=Path)
    a = p.parse_args()

    if a.marker_dir:
        a.marker_dir.mkdir(parents=True, exist_ok=True)
        (a.marker_dir / f"{a.input.stem}+{a.mode}+{time.time_ns()}").touch()

    out = Path(os.environ["EXPERIMENT_RUN_DIR"]) / "out.txt"
    if a.mode == "nowrite":
        return 0
    text = a.content.read_text() if a.content else f"{a.input.name}\n"
    out.write_text(text)
    if a.mode == "hang":
        time.sleep(60)
    elif a.mode == "gate" and a.gate:
        while not a.gate.exists():
            time.sleep(0.05)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
