"""A call's recording: both sides in one stereo WAV, the caller on the left and the other side on the right.

The recorder joins the call's room as a hidden listener: it publishes nothing, and nothing is sent anywhere but
the file it writes.
"""
import array
import asyncio
import io
import logging
import wave

log = logging.getLogger("verilays")

RATE = 16000


def mix(left, right, rate=RATE) -> bytes:
    """left, right: (seconds after the start, 16-bit mono samples) or None. Interleaved 16-bit stereo, each side
    placed from the moment it started and padded with silence.
    """
    sides = []
    for side in (left, right):
        if side is None:
            sides.append(array.array("h"))
            continue
        start, data = side
        sides.append(array.array("h", bytes(2 * round(start * rate))) + array.array("h", data))
    length = max(len(side) for side in sides)
    stereo = array.array("h", bytes(4 * length))
    for channel, side in enumerate(sides):
        stereo[channel:channel + 2 * len(side):2] = side
    return stereo.tobytes()


def wav(stereo: bytes, rate=RATE) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(stereo)
    return out.getvalue()


class Recorder:
    """Listens to one call's room: `caller` is the identity of our caller, `callee` of the other side."""

    def __init__(self, url, token, caller, callee, path):
        from livekit import rtc

        self.url, self.token, self.path = url, token, path
        self.sides = {caller: 0, callee: 1}
        self.parts = [None, None]  # per side: (seconds after the start, bytearray)
        self.tasks = []
        self.room = rtc.Room()

        @self.room.on("track_subscribed")
        def heard(track, publication, participant):
            if participant.identity in self.sides and track.kind == rtc.TrackKind.KIND_AUDIO:
                self.tasks.append(asyncio.create_task(self._listen(track, self.sides[participant.identity])))

    async def start(self):
        self.started = asyncio.get_running_loop().time()
        await self.room.connect(self.url, self.token)

    async def _listen(self, track, side):
        from livekit import rtc

        loop = asyncio.get_running_loop()
        async for event in rtc.AudioStream(track, sample_rate=RATE, num_channels=1):
            if self.parts[side] is None:
                self.parts[side] = (loop.time() - self.started, bytearray())
            self.parts[side][1].extend(bytes(event.frame.data))

    async def stop(self):
        """Write the file. A recording that fails is logged, never fails the call."""
        for task in self.tasks:
            task.cancel()
        try:
            await self.room.disconnect()
            with open(self.path, "wb") as f:
                f.write(wav(mix(*[(part[0], bytes(part[1])) if part else None for part in self.parts])))
        except Exception:
            log.warning("couldn't save the recording to %s", self.path, exc_info=True)
