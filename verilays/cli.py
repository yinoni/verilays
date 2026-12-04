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
@click.option("--records", "records_path", required=False, default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="Records as they are now: CSV/Excel, JSON, or a Google Calendar .ics export. "
                   "Omit when the setup uses system postgres or google_calendar (live).")
@click.option("--setup", "setup_path", required=False, default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="YAML: how each tool's calls are checked. Without it, prints the tools found and a draft setup.")
@click.option("--source", "source", default=None,
              help="Name the calls are stored under (with VERILAYS_DSN); a rerun skips calls already checked "
                   "under it. Default: the platform (retell, vapi, langfuse), or a fingerprint of the file.")
@click.option("--recheck", is_flag=True, default=False,
              help="Re-check actions that already have a final look-back verdict in the store.")
@click.option("--rate", "rate", type=float, default=5.0,
              help="Max live lookups per second (postgres / google_calendar). Default 5.")
def backfill(actions_path, records_path, setup_path, source, recheck, rate):
    """Check past calls from files or live systems. Only reads; never calls the agent's tools."""
    import datetime

    from verilays import lookback
    from verilays.lookback.compare import check_action, mark_duplicates
    from verilays.lookback.live import PostgresConnections, RateLimiter, check_live
    from verilays.lookback.persist import persist_verdicts, should_check, verdict_from_row
    from verilays.lookback.types import Verdict
    from verilays.store import find_lookback_action

    setup_text = None
    if setup_path is not None:
        with open(setup_path, encoding="utf-8") as f:
            setup_text = f.read()
    try:
        columns = lookback.read_columns(setup_text) if setup_text is not None else {}
        actions = lookback.load_actions(actions_path, columns=columns)
    except lookback.FileError as e:
        raise click.ClickException(str(e))

    if setup_text is None:
        if records_path is None:
            raise click.UsageError("without --setup, pass --records so a draft setup can be guessed")
        try:
            records = lookback.load_records(records_path)
        except lookback.FileError as e:
            raise click.ClickException(str(e))
        click.echo(lookback.render_draft(actions, records))
        return

    try:
        setups = lookback.read_setup(setup_text)
    except lookback.FileError as e:
        raise click.ClickException(str(e))

    live = any((s.system or "").split(":")[0] in ("postgres", "google_calendar") for s in setups.values())
    if not live and records_path is None:
        raise click.UsageError("pass --records, or set system: postgres / google_calendar in the setup")

    records = None
    if records_path is not None:
        try:
            records = lookback.load_records(records_path)
        except lookback.FileError as e:
            raise click.ClickException(str(e))

    dsn = os.environ.get("VERILAYS_DSN")
    if dsn:
        verilays.init(dsn)

    if source is None:
        source = lookback.default_source(actions_path)

    checked_at = datetime.datetime.now(datetime.timezone.utc)
    limiter = RateLimiter(rate)
    connections = PostgresConnections()
    verdicts = []
    try:
        for action in actions:
            setup = setups.get(action.tool)
            if setup is None:
                # Listed once in the report, never stored: there's nothing to check again later.
                verdicts.append(Verdict(action, "unchecked", f"the setup has no check for {action.tool}",
                                        no_setup=True))
                continue
            # Final rows stay as stored: count as skipped, keep them in the report, don't re-check.
            if dsn:
                existing = find_lookback_action(dsn, source, action.call_id)
                if not should_check(existing, recheck):
                    verdicts.append(verdict_from_row(action, existing))
                    continue
            system = (setup.system or "").split(":")[0]
            if system in ("postgres", "google_calendar"):
                verdicts.append(check_live(action, setup, limiter, connections=connections))
            else:
                if records is None:
                    raise click.ClickException(f"tool {action.tool}: needs --records (system is not live)")
                verdicts.append(check_action(action, setup, records))
    finally:
        connections.close()
    mark_duplicates(verdicts)

    if dsn:
        counts = persist_verdicts(dsn, source, verdicts, setups, checked_at, recheck=recheck)
        click.echo(f"Store ({source}): wrote {counts['written']}, skipped {counts['skipped']}.", err=True)

    click.echo(lookback.render(verdicts, checked_at, source=source if dsn else None))
