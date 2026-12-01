"""`verilays tester run`: connect the speech services and the phone line, call, then print the verdicts."""
import asyncio
import datetime
import secrets

from livekit import api, rtc
from livekit.agents import AgentSession, inference, room_io, utils

import verilays
from verilays.tester.caller import Caller
from verilays.tester.phone import CALLEE, PhoneLine
from verilays.tester.run import booked_times, check_store, in_one_run, play, report, run_call
from verilays.tester.scenarios import SCENARIOS, scenario_dates
from verilays.tester.slot import TIMEZONE
from verilays.worker import run_once

# LiveKit Inference: billed through the LiveKit project, no other accounts.
STT_MODEL = "deepgram/nova-3"
LLM_MODEL = "openai/gpt-4.1-mini"
TTS_MODEL = "cartesia/sonic-3"


SETTLE_SLEEP = asyncio.sleep


def run_tester(settings, number, language, names=()) -> str:
    """names: which scenarios to play; none means all of them."""
    check_store(settings.dsn)
    now = datetime.datetime.now(TIMEZONE)
    taken = booked_times(settings.calendar, settings.email, since=now)
    verilays.init(settings.dsn)
    dates = scenario_dates(now, taken)

    def make_caller(plan):
        return Caller(plan=plan, dates=dates, email=settings.email, language=language, taken=taken)

    async def dial(caller):
        return await _call(settings, number, language, caller)

    scenarios = [SCENARIOS[name] for name in names or SCENARIOS]
    with in_one_run() as run_id:
        results = asyncio.run(play(scenarios, make_caller, dial, check=lambda: run_once(run_id=run_id),
                                   sleep=SETTLE_SLEEP))
    return report(settings.dsn, run_id, results, dates, settings.email, settings.calendar)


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
            await room.disconnect()
