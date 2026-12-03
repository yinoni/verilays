"""Look-back: check past tool calls against the records as they are now, from files.

Self-contained: it imports only the standard library and PyYAML, and only relative imports inside this
folder, so it runs where psycopg, the Google libraries and OpenTelemetry aren't installed.
"""
from .compare import run_lookback
from .csv_io import FileError, read_actions, read_records
from .report_text import render
from .setup_yaml import read_setup
from .types import Action, FieldDiff, ToolSetup, Verdict

__all__ = ["Action", "FieldDiff", "FileError", "ToolSetup", "Verdict", "read_actions", "read_records",
           "read_setup", "render", "run_lookback"]
