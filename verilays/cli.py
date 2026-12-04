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


def _pull_options(command):
    for option in reversed([
        click.option("--from", "platform", type=click.Choice(["retell", "vapi", "langfuse"]),
                      help="Pull past calls straight from the platform with the team's own key (instead of "
                           "--actions). Keys: RETELL_API_KEY, VAPI_API_KEY, or LANGFUSE_PUBLIC_KEY + "
                           "LANGFUSE_SECRET_KEY (+ LANGFUSE_BASE_URL)."),
        click.option("--since", default="7d", show_default=True,
                     help="With --from: the window's start, a duration back from now (7d, 12h) or an ISO time."),
        click.option("--until", default=None, help="With --from: the window's end, an ISO time. Default: now."),
        click.option("--agent", "agents", multiple=True,
                     help="With --from retell/vapi: only this agent's (assistant's) calls. Repeatable."),
        click.option("--tool", "tools", multiple=True, help="With --from: only this tool's calls. Repeatable."),
        click.option("--sample", default="50", show_default=True,
                     help="With --from: the latest N calls (Langfuse: N tool calls per tool), or all."),
    ]):
        command = option(command)
    return command


def _pull(platform, since, until, agents, tools, sample, rate):
    from verilays.lookback import pull
    from verilays.lookback.live import RateLimiter

    try:
        since_at = pull.parse_moment(since)
        until_at = pull.parse_moment(until) if until else None
        return pull.pull(platform, since_at, until_at, agents=agents, tools=tools,
                         sample=pull.parse_sample(sample), limiter=RateLimiter(rate))
    except pull.PullError as e:
        raise click.ClickException(str(e))


@main.command()
@click.option("--actions", "actions_path", required=False, default=None,
              type=click.Path(exists=True, dir_okay=False),
              help="Past calls: CSV/Excel, or a Retell / Vapi / Langfuse JSON export. Or use --from.")
@_pull_options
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
              help="Max requests per second to the platform (--from) and to live systems. Default 5.")
@click.option("--no-langfuse-scores", is_flag=True, default=False,
              help="With --from langfuse: don't send the verdicts back to Langfuse as the verilays score.")
@click.option("--write-to-retell", is_flag=True, default=False,
              help="Retell calls only: write each call's verdict onto the call, as a `verilays` entry in its "
                   "metadata (the call's other metadata is kept). Needs a RETELL_API_KEY that can edit calls.")
def backfill(actions_path, platform, since, until, agents, tools, sample, records_path, setup_path, source,
             recheck, rate, no_langfuse_scores, write_to_retell):
    """Check past calls from files or live systems. Only reads, unless asked to write the verdicts back
    (--write-to-retell, the Langfuse score); never calls the agent's tools.
    """
    import datetime

    from verilays import lookback
    from verilays.lookback.compare import check_action, fetch_failed, mark_duplicates
    from verilays.lookback.live import PostgresConnections, RateLimiter, check_live
    from verilays.lookback.persist import persist_verdicts, should_check, verdict_from_row
    from verilays.lookback.types import Verdict
    from verilays.store import find_lookback_action

    if (actions_path is None) == (platform is None):
        raise click.UsageError("pass --actions FILE or --from retell|vapi|langfuse (one of them)")
    # None: the file can't be read, and reading it below says why.
    if write_to_retell and (platform or _source_or_none(actions_path)) not in ("retell", None):
        raise click.UsageError("--write-to-retell works on Retell calls: use --from retell, or a Retell export "
                               "(or a file `verilays pull --from retell` wrote) as --actions")
    if write_to_retell and tools:
        raise click.UsageError("--write-to-retell writes one note per call, so it needs every tool of the call: "
                               "leave out --tool")

    setup_text = None
    if setup_path is not None:
        with open(setup_path, encoding="utf-8") as f:
            setup_text = f.read()
    pulled = None
    if platform is not None:
        pulled = _pull(platform, since, until, agents, tools, sample, rate)
        actions = pulled.actions
    else:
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
        click.echo(lookback.render_draft([a for a in actions if not a.fetch_error], records))
        return

    try:
        setups = lookback.read_setup(setup_text)
    except lookback.FileError as e:
        raise click.ClickException(str(e))

    if write_to_retell and actions_path is not None:
        held = _lean_file_tools(actions_path)
        if held is not None and not set(setups) <= set(held):
            raise click.UsageError(
                f"--write-to-retell writes one note per call, so it needs every tool the setup checks, but this "
                f"file holds only {', '.join(held) or 'no tools'}: pull it again without --tool, with this setup")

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
        source = platform or lookback.default_source(actions_path)

    checked_at = datetime.datetime.now(datetime.timezone.utc)
    limiter = RateLimiter(rate)
    connections = PostgresConnections()
    verdicts = []
    try:
        for action in actions:
            if action.fetch_error:
                verdicts.append(fetch_failed(action))
                continue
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

    wrote = []
    if platform == "langfuse" and not no_langfuse_scores:
        sent = _send_langfuse_scores(verdicts)
        if sent:
            wrote.append(f"sent {_count(sent, 'verdict')} to Langfuse as the verilays score")
    if write_to_retell:
        written = _write_to_retell(verdicts, checked_at, limiter)
        if written:
            wrote.append(f"wrote the verdict onto {_count(written, 'Retell call')} (the verilays metadata entry)")

    click.echo(lookback.render(verdicts, checked_at, source=source if dsn else None, pulled=pulled, wrote=wrote))


def _count(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def _send_langfuse_scores(verdicts):
    """The verdicts back on the Langfuse tool calls as the verilays score. A failure warns, never stops."""
    from verilays.lookback.pull import send_langfuse_scores

    try:
        sent = send_langfuse_scores(verdicts)
    except ImportError:
        click.echo("Not sent to Langfuse: install the langfuse extra (pip install \"verilays[langfuse]\") to "
                   "see the verdicts as scores there.", err=True)
        return 0
    except Exception as e:  # the report matters more than the scores: say so and carry on
        click.echo(f"Couldn't send the verdicts to Langfuse: {e}", err=True)
        return 0
    click.echo(f"Langfuse: sent {sent} verdicts as the verilays score.", err=True)
    return sent


def _source_or_none(actions_path):
    from verilays import lookback

    try:
        return lookback.default_source(actions_path)
    except lookback.FileError:
        return None


def _lean_file_tools(actions_path):
    """The tools a `verilays pull` file holds every call of; None for any other file."""
    import json

    try:
        with open(actions_path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "verilays_actions" not in data:
        return None
    tools = data.get("tools")
    return [str(tool) for tool in tools] if isinstance(tools, list) else []


def _write_to_retell(verdicts, checked_at, limiter):
    """Each call's verdict onto the Retell call; returns how many were written. A failure is said, never
    stops the report or the store.
    """
    from verilays.lookback.writeback import call_notes, write_to_retell

    try:
        done = write_to_retell(call_notes(verdicts, checked_at), limiter)
    except Exception as e:  # the report matters more than the notes: say so and carry on
        click.echo(f"Couldn't write the verdicts back to Retell: {e}", err=True)
        return 0
    for message in done.messages:
        click.echo(message, err=True)
    click.echo(done.summary(), err=True)
    return done.written


@main.command("pull")
@_pull_options
@click.option("--setup", "setup_path", required=True, type=click.Path(exists=True, dir_okay=False),
              help="YAML: which tools are checked and which fields compared; only those go in the file.")
@click.option("--out", "out_path", required=True, type=click.Path(dir_okay=False, writable=True),
              help="Where to write the actions file (JSON), e.g. actions.json.")
@click.option("--rate", "rate", type=float, default=5.0, help="Max requests per second. Default 5.")
def pull_command(platform, since, until, agents, tools, sample, setup_path, out_path, rate):
    """Write a lean actions file: only the tools the setup checks and the fields it compares.
    Send it instead of a key; `verilays backfill --actions FILE` reads it back.
    """
    from verilays import lookback
    from verilays.lookback.pull import lean_file

    if platform is None:
        raise click.UsageError("pass --from retell|vapi|langfuse")
    with open(setup_path, encoding="utf-8") as f:
        try:
            setups = lookback.read_setup(f.read())
        except lookback.FileError as e:
            raise click.ClickException(str(e))
    pulled = _pull(platform, since, until, agents, tools, sample, rate)
    text, rows = lean_file(pulled, setups)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)
    click.echo(pulled.summary(), err=True)
    failed = sum(1 for action in pulled.actions if action.fetch_error)
    click.echo(f"Wrote {rows} tool calls to {out_path}"
               + (f" ({failed} calls couldn't be fetched and aren't in it)." if failed else "."), err=True)
