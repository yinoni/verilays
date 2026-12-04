import importlib
import logging
import os
import signal
import sys
import threading

import click

import verilays
from verilays.mcp import serve
from verilays.report import report as build_report
from verilays.worker import retry_check_errors, run_every, run_once


@click.group()
def main():
    pass


@main.command()
@click.option("--app", help="Module with custom find= or verify= tools, e.g. myapp.tools. Not needed for"
                            " action.postgres.")
@click.option("--once", is_flag=True, help="Check every pending action once, then exit.")
@click.option("--every", type=float, help="Check every N seconds until stopped (Ctrl-C or SIGTERM).")
def worker(app, once, every):
    """Check pending actions. The action store's DSN comes from VERILAYS_DSN or the app's init."""
    if once and every is not None:
        raise click.UsageError("pass --once or --every N, not both")
    if not once and every is None:
        raise click.UsageError("pass --once or --every N")
    if app:
        sys.path.insert(0, os.getcwd())
        try:
            importlib.import_module(app)
        except ImportError as e:
            raise click.ClickException(f"can't import --app {app}: {e}")
    if verilays._dsn is None:
        if "VERILAYS_DSN" not in os.environ:
            raise click.ClickException("no DSN: set VERILAYS_DSN, or have --app call verilays.init(dsn)")
        verilays.init(os.environ["VERILAYS_DSN"])
    logging.basicConfig(format="%(levelname)s %(message)s")
    logging.getLogger("verilays").setLevel(logging.INFO)
    retry_check_errors()
    if once:
        run_once()
        return

    # SIGTERM (docker stop) finishes the current pass, then exits, instead of killing it mid-way.
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda signum, frame: stop.set())
    run_every(every, stop)


@main.command()
def report():
    """Print action counts per tool and status, then every action that needs attention."""
    if "VERILAYS_DSN" not in os.environ:
        raise click.ClickException("no DSN: set VERILAYS_DSN to the action store's URL")
    click.echo(build_report(os.environ["VERILAYS_DSN"]))


@main.command("mcp")
def mcp_server():
    """Run a read-only MCP server over stdio, so an agent can ask which actions failed."""
    if "VERILAYS_DSN" not in os.environ:
        raise click.ClickException("no DSN: set VERILAYS_DSN to the action store's URL")
    try:
        import mcp  # noqa: F401
    except ImportError:
        raise click.ClickException("the MCP server needs the mcp extra: pip install \"verilays[mcp]\"")
    serve(os.environ["VERILAYS_DSN"])


@main.command()
@click.option("--actions", "actions_path", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Past calls: CSV/Excel, or a Retell / Vapi / Langfuse JSON export.")
@click.option("--records", "records_path", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Records as they are now: CSV/Excel, JSON, or a Google Calendar .ics export.")
@click.option("--setup", "setup_path", required=False, default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="YAML: how each tool's calls are checked. Without it, prints the tools found and a draft setup.")
def backfill(actions_path, records_path, setup_path):
    """Check past calls from files: which of them really happened. Only reads the files."""
    import datetime

    from verilays import lookback

    setup_text = None
    if setup_path is not None:
        with open(setup_path, encoding="utf-8") as f:
            setup_text = f.read()
    try:
        columns = lookback.read_columns(setup_text) if setup_text is not None else {}
        actions = lookback.load_actions(actions_path, columns=columns)
        records = lookback.load_records(records_path)
    except lookback.FileError as e:
        raise click.ClickException(str(e))
    if setup_text is None:
        click.echo(lookback.render_draft(actions, records))
        return
    try:
        setups = lookback.read_setup(setup_text)
    except lookback.FileError as e:
        raise click.ClickException(str(e))
    checked_at = datetime.datetime.now(datetime.timezone.utc)
    click.echo(lookback.render(lookback.run_lookback(actions, records, setups), checked_at))
