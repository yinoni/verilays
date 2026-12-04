"""Look-back: check past tool calls against the records as they are now, from files.

Self-contained core: standard library + PyYAML (Excel is an optional extra). Live Postgres /
Google Calendar and the action-store writer are separate modules the CLI imports when needed —
loading this package must not pull psycopg, Google, or OpenTelemetry.
"""
from .compare import mark_duplicates, run_lookback
from .csv_io import FileError, read_actions, read_records
from .guess import draft_setup, render_draft, summarize_tools
from .load import default_source, load_actions, load_records
from .report_text import render
from .setup_yaml import read_columns, read_setup
from .types import Action, FieldDiff, ToolSetup, Verdict

__all__ = [
    "Action", "FieldDiff", "FileError", "ToolSetup", "Verdict",
    "default_source", "draft_setup", "load_actions", "load_records", "mark_duplicates",
    "read_actions", "read_columns", "read_records", "read_setup",
    "render", "render_draft", "run_lookback", "summarize_tools",
]
