"""Putting both sides of a call into one stereo recording. Pure: no room, no phone."""
import array
import io
import wave

from verilays.tester.audio import mix, wav


def samples(*values):
    return array.array("h", values).tobytes()


def test_each_side_goes_in_its_own_channel_from_the_moment_it_started():
    # Rate 4: the other side started half a second (2 samples) after the caller.
    stereo = mix((0.0, samples(1, 2, 3, 4)), (0.5, samples(9, 9)), rate=4)
    assert array.array("h", stereo).tolist() == [1, 0, 2, 0, 3, 9, 4, 9]


def test_the_shorter_side_is_padded_with_silence():
    stereo = mix((0.0, samples(1)), (0.0, samples(5, 6, 7)), rate=4)
    assert array.array("h", stereo).tolist() == [1, 5, 0, 6, 0, 7]


def test_a_side_that_never_spoke_is_silence():
    stereo = mix((0.0, samples(1, 2)), None, rate=4)
    assert array.array("h", stereo).tolist() == [1, 0, 2, 0]


def test_the_file_is_a_playable_stereo_wav():
    data = wav(mix((0.0, samples(1, 2)), (0.0, samples(3, 4)), rate=16000), rate=16000)
    with wave.open(io.BytesIO(data)) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == (2, 2, 16000, 2)
