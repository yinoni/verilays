"""Look-back: check past tool calls against the records as they are now, from files.

Self-contained: it imports only the standard library and PyYAML (Excel is an optional extra), and only
relative imports inside this folder, so it runs where psycopg, the Google libraries and OpenTelemetry
aren't installed.
"""
from .compare import run_lookback
from .csv_io import FileError, read_actions, read_records
from .guess import draft_setup, render_draft, summarize_tools
from .load import load_actions, load_records
from .report_text import render
from .setup_yaml import read_columns, read_setup
from .types import Action, FieldDiff, ToolSetup, Verdict

__all__ = [
    "Action", "FieldDiff", "FileError", "ToolSetup", "Verdict",
    "draft_setup", "load_actions", "load_records", "read_actions", "read_records", "read_columns", "read_setup",
    "render", "render_draft", "run_lookback", "summarize_tools",
]
