"""`verilays tester run`: connect the speech services and the phone line, call, then print the verdicts."""
import asyncio
import logging
import datetime
import pathlib
import secrets

from livekit import api, rtc
from livekit.agents import AgentSession, inference, room_io, utils

import verilays
from verilays.tester.audio import Recorder
from verilays.tester.caller import Caller
from verilays.tester.phone import CALLEE, PhoneLine
from verilays.tester.run import booked_times, check_store, in_one_run, play, report, run_call
from verilays.tester.scenarios import SCENARIOS, scenario_dates
from verilays.tester.slot import TIMEZONE
from verilays.worker import run_once

log = logging.getLogger("verilays")

# LiveKit Inference: billed through the LiveKit project, no other accounts.
STT_MODEL = "deepgram/nova-3"
LLM_MODEL = "openai/gpt-4.1-mini"
TTS_MODEL = "cartesia/sonic-3"


SETTLE_SLEEP = asyncio.sleep


def run_tester(settings, number, language, names=(), out_dir=None) -> str:
    """names: which scenarios to play; none means all of them. out_dir: where the report, recordings and
    transcripts go; by default a new folder under verilays-tester-runs/.
    """
    out_dir = pathlib.Path(out_dir or f"verilays-tester-runs/{datetime.datetime.now():%Y%m%d-%H%M%S}")
    out_dir.mkdir(parents=True, exist_ok=True)
    check_store(settings.dsn)
    now = datetime.datetime.now(TIMEZONE)
    taken = booked_times(settings.calendar, settings.email, since=now)
    verilays.init(settings.dsn)
    dates = scenario_dates(now, taken)

    made = []

    def make_caller(plan):
        caller = Caller(plan=plan, dates=dates, email=settings.email, language=language, taken=taken)
        made.append(caller)
        caller.recording = out_dir / f"call-{len(made)}-{plan.key}.wav"
        return caller

    async def dial(caller):
        return await _call(settings, number, language, caller)

    scenarios = [SCENARIOS[name] for name in names or SCENARIOS]
    with in_one_run() as run_id:
        results = asyncio.run(play(scenarios, make_caller, dial, check=lambda: run_once(run_id=run_id),
                                   sleep=SETTLE_SLEEP))
    return report(settings.dsn, run_id, results, dates, settings.email, settings.calendar, out_dir=out_dir,
                  language=language)


async def _call(settings, number, language, caller):
    room_name = f"verilays-tester-{secrets.token_hex(4)}"
    keys = {"api_key": settings.livekit_api_key, "api_secret": settings.livekit_api_secret}
    token = (api.AccessToken(**keys)
             .with_identity("verilays-tester")
             .with_grants(api.VideoGrants(room_join=True, room=room_name))
             .to_jwt())
    async with utils.http_context.open(), api.LiveKitAPI(url=settings.livekit_url, **keys) as lkapi:
        room = rtc.Room()
        await room.connect(settings.livekit_url, token)
        recorder = None
        if getattr(caller, "recording", None):
            listener = (api.AccessToken(**keys).with_identity("verilays-recorder")
                        .with_grants(api.VideoGrants(room_join=True, room=room_name, can_publish=False,
                                                     can_publish_data=False, hidden=True)).to_jwt())
            recorder = Recorder(settings.livekit_url, listener, "verilays-tester", CALLEE, caller.recording)
            try:
                await recorder.start()
            except Exception:
                log.warning("couldn't start recording the call", exc_info=True)
                recorder = None
        try:
            async with AgentSession(
                stt=inference.STT(STT_MODEL, language=language, **keys),
                llm=inference.LLM(LLM_MODEL, **keys),
                tts=inference.TTS(TTS_MODEL, language=language, **keys),
            ) as session:
                line = PhoneLine(settings, number, room, lkapi)
                # record=False: nothing about the call is uploaded anywhere but the speech services.
                await session.start(caller, room=room, record=False,
                                    room_options=room_io.RoomOptions(participant_identity=CALLEE))
                return await run_call(line, session, caller)
        finally:
            if recorder:
                await recorder.stop()
            await room.disconnect()
