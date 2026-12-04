"""Build the try-it page into web/dist/: the page, the look-back core's Python files and the example files.

    python web/build.py                 # then serve web/dist/ with any static server:
    python -m http.server -d web/dist 8080

The page loads Python in the browser (Pyodide) and runs these files there; nothing is uploaded.
"""
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "web" / "try"
CORE = ROOT / "verilays" / "lookback"
EXAMPLES = ROOT / "examples" / "lookback"
# Only these need what a browser doesn't have (a database, Google, the store), or write to an account.
SERVER_ONLY = {"live.py", "persist.py", "writeback.py"}
EXAMPLE_FILES = ["calls.json", "calendar.ics"]


def build(out=ROOT / "web" / "dist"):
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(PAGE, out)
    engine = out / "engine" / "lookback"
    engine.mkdir(parents=True)
    python = sorted(path.name for path in CORE.glob("*.py") if path.name not in SERVER_ONLY)
    for name in python:
        shutil.copy(CORE / name, engine / name)
    (out / "examples").mkdir()
    for name in EXAMPLE_FILES:
        shutil.copy(EXAMPLES / name, out / "examples" / name)
    (out / "engine" / "manifest.json").write_text(json.dumps({"python": python, "examples": EXAMPLE_FILES}))
    return out


if __name__ == "__main__":
    print(f"Built {build(*sys.argv[1:])}")
