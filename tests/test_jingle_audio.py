import io
import json
import math
import shutil
import struct
import subprocess
import wave

import pytest

from botka.services.jingle_audio import InvalidJingleAudio, prepare_jingle

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="requires FFmpeg")


def ffmpeg(*args, audio=None):
    return subprocess.run(
        ["ffmpeg", "-hide_banner", *args],
        input=audio,
        capture_output=True,
        check=True,
        timeout=10,
    )


def measure(wav):
    result = ffmpeg(
        "-i",
        "pipe:0",
        "-af",
        "loudnorm=print_format=json",
        "-f",
        "null",
        "-",
        audio=wav,
    )
    log = result.stderr.decode()
    report, _ = json.JSONDecoder().raw_decode(log[log.index("{") :])
    return float(report["input_i"]), float(report["input_tp"])


@pytest.mark.parametrize(
    ("format", "codec", "duration", "expected_duration"),
    [
        ("wav", "pcm_s16le", 18, 15),
        ("mp3", "libmp3lame", 18, 15),
        ("ogg", "libopus", 12, 12),
    ],
)
def test_prepare_jingle_crops_and_normalizes_input(
    format, codec, duration, expected_duration
):
    source = ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:sample_rate=48000:duration={duration}",
        "-c:a",
        codec,
        "-f",
        format,
        "pipe:1",
    ).stdout
    stored = prepare_jingle(source)

    with wave.open(io.BytesIO(stored)) as clip:
        assert (clip.getnchannels(), clip.getframerate(), clip.getsampwidth()) == (
            2,
            44_100,
            2,
        )
        assert clip.getnframes() == expected_duration * 44_100
    loudness, peak = measure(stored)
    assert loudness == pytest.approx(-10, abs=0.1)
    assert peak <= -1


@pytest.mark.parametrize("gain", [1, 0.1])
def test_prepare_jingle_reduces_volume_gaps_at_different_source_levels(tmp_path, gain):
    source = tmp_path / "quiet-and-loud.wav"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        f"aevalsrc={gain}*if(lt(t\\,2)\\,0.04\\,0.4)*sin(2*PI*440*t):s=44100:d=4",
        "-c:a",
        "pcm_s16le",
        str(source),
    )
    stored = prepare_jingle(source.read_bytes())

    mean_squares = []
    with wave.open(io.BytesIO(stored)) as clip:
        rate = clip.getframerate()
        for start in (0.5, 2.5):
            clip.setpos(int(start * rate))
            samples = struct.iter_unpack("<h", clip.readframes(rate))
            mean_squares.append(sum(sample**2 for (sample,) in samples) / (rate * 2))

    quiet, loud = mean_squares
    gap_db = 10 * math.log10(loud / quiet)
    assert gap_db <= 14  # The source has a 20 dB gap.
    loudness, peak = measure(stored)
    assert loudness == pytest.approx(-10, abs=0.1)
    assert peak <= -1


def test_prepare_jingle_respects_true_peak_on_transients(tmp_path):
    source = tmp_path / "transients.wav"
    ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "aevalsrc=if(eq(mod(n\\,4410)\\,0)\\,0.999\\,0.005*sin(n/16)):s=44100:d=2",
        "-ac",
        "2",
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        str(source),
    )

    _, peak = measure(prepare_jingle(source.read_bytes()))
    assert -1.2 <= peak <= -1


def test_prepare_jingle_rejects_non_audio():
    with pytest.raises(InvalidJingleAudio):
        prepare_jingle(b"invalid audio data")
