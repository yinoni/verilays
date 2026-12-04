"""The look-back core runs where psycopg, the Google libraries and OpenTelemetry aren't installed
(a browser's Python, a bare script).
"""
import subprocess
import sys
from pathlib import Path

import verilays

PACKAGE = Path(verilays.__file__).parent
CASE = Path(__file__).parent / "cases" / "mismatch"

# Fails the import of the heavy libraries, and of the rest of verilays, as if they weren't installed.
SCRIPT = f"""
import sys

BLOCKED = ("psycopg", "google", "googleapiclient", "google_auth_httplib2", "httplib2", "opentelemetry",
           "verilays")


class NotInstalled:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in BLOCKED:
            raise ModuleNotFoundError(f"No module named {{name!r}}")


sys.meta_path.insert(0, NotInstalled())
sys.path.insert(0, {str(PACKAGE)!r})  # verilays/, so `import lookback` does not load verilays

import datetime
import lookback

case = {str(CASE)!r}
read = lambda name: open(f"{{case}}/{{name}}").read()
verdicts = lookback.run_lookback(lookback.read_actions(read("actions.csv")), lookback.read_records(read("records.csv")),
                                 lookback.read_setup(read("setup.yaml")))
print(lookback.render(verdicts, datetime.datetime(2026, 12, 3, 12, 0)))
"""


def test_the_core_imports_and_runs_without_psycopg_google_or_opentelemetry():
    run = subprocess.run([sys.executable, "-c", SCRIPT], capture_output=True, text=True)

    assert run.returncode == 0, run.stderr
    assert "call-1  mismatch  start_time: expected 2026-11-03T10:00:00Z, got 2026-11-03T11:00:00Z" in run.stdout


def test_the_blocker_really_blocks_them():
    """Without this, the test above would pass even if the blocker let psycopg through."""
    script = SCRIPT.split("import datetime")[0] + "import psycopg\n"
    run = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True)

    assert "No module named 'psycopg'" in run.stderr
