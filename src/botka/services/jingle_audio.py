from __future__ import annotations

import io
import json
import math
import subprocess
import wave

MAX_SECONDS = 15
SAMPLE_RATE = 44_100
CHANNELS = 2
TARGET_LUFS = -10
MAX_TRUE_PEAK = -1

_STEREO = ("-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS))
_FLOAT_PCM = ("-f", "f32le", *_STEREO)
_INT_PCM = ("-f", "s16le", *_STEREO)
_COMPRESSOR = "acompressor=ratio=4:attack=10:release=120:detection=rms:link=maximum"
_LOUDNORM = f"loudnorm=I={TARGET_LUFS}:TP={MAX_TRUE_PEAK}:LRA=50"
_MEASUREMENTS = ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")


class InvalidJingleAudio(ValueError):
    pass


class JingleAudioUnavailable(RuntimeError):
    pass


def _ffmpeg(
    audio: bytes, source: tuple[str, ...], *output: str, measure: bool = False
) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostats",
                "-nostdin",
                "-xerror",
                "-loglevel",
                "info" if measure else "error",
                "-max_alloc",
                "67108864",
                "-filter_threads",
                "1",
                "-threads",
                "1",
                "-protocol_whitelist",
                "pipe",
                *source,
                "-i",
                "pipe:0",
                "-map",
                "0:a:0",
                *output,
            ],
            input=audio,
            capture_output=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise JingleAudioUnavailable("Could not run FFmpeg") from exc


def _filter_pcm(
    pcm: bytes, source: tuple[str, ...], filters: str, *output: str
) -> bytes:
    result = _ffmpeg(pcm, source, "-af", filters, *output, "pipe:1")
    if result.returncode or not result.stdout:
        raise JingleAudioUnavailable("Could not process jingle PCM")
    return result.stdout


def _measure(pcm: bytes, source: tuple[str, ...], *filters: str) -> dict[str, float]:
    result = _ffmpeg(
        pcm,
        source,
        "-af",
        ",".join((*filters, f"{_LOUDNORM}:print_format=json")),
        "-f",
        "null",
        "-",
        measure=True,
    )
    if result.returncode:
        raise JingleAudioUnavailable("Could not measure jingle loudness")
    report = result.stderr[result.stderr.rfind(b"{") : result.stderr.rfind(b"}") + 1]
    try:
        stats = json.loads(report)
        return {name: float(stats[name]) for name in _MEASUREMENTS}
    except (KeyError, TypeError, ValueError) as exc:
        raise JingleAudioUnavailable(
            "Could not read FFmpeg loudness measurements"
        ) from exc


def prepare_jingle(audio: bytes) -> bytes:
    """Crop and compress the decoded audio, then normalize it to a stereo WAV."""
    decoded = _ffmpeg(
        audio,
        ("-format_whitelist", "wav,mp3,ogg"),
        "-t",
        str(MAX_SECONDS),
        *_FLOAT_PCM,
        "pipe:1",
    )
    if decoded.returncode or not decoded.stdout:
        raise InvalidJingleAudio("Could not decode WAV, MP3, or Ogg audio")

    frame_size = CHANNELS * 4  # float32 interleaved PCM
    frames = min(len(decoded.stdout) // frame_size, SAMPLE_RATE * MAX_SECONDS)
    pcm = decoded.stdout[: frames * frame_size]
    stats = _measure(pcm, _FLOAT_PCM)

    filters = []
    if math.isfinite(stats["input_i"]):
        # Set the threshold relative to the source so quieter clips get compression too.
        threshold = max(-60, min(-12, stats["input_i"] - 12))
        filters.append(f"{_COMPRESSOR}:threshold={threshold:.2f}dB")
        stats = _measure(pcm, _FLOAT_PCM, *filters)

    if math.isfinite(stats["input_i"]):
        filters.append(
            ":".join(
                (
                    _LOUDNORM,
                    f"measured_I={stats['input_i']}",
                    f"measured_TP={stats['input_tp']}",
                    f"measured_LRA={stats['input_lra']}",
                    f"measured_thresh={stats['input_thresh']}",
                    f"offset={stats['target_offset']}",
                    "linear=true",
                )
            )
        )
    normalized = _filter_pcm(pcm, _FLOAT_PCM, ",".join(filters) or "anull", *_INT_PCM)
    normalized = normalized[: frames * CHANNELS * 2]

    # Measure the resampled, quantized output rather than the limiter's internal signal.
    final = _measure(normalized, _INT_PCM)
    loudness = final["input_i"]
    peak = final["input_tp"]
    gain = min(
        TARGET_LUFS - loudness if math.isfinite(loudness) else 0,
        MAX_TRUE_PEAK - 0.02 - peak,
    )
    if abs(gain) >= 0.05 or peak > MAX_TRUE_PEAK:
        normalized = _filter_pcm(normalized, _INT_PCM, f"volume={gain}dB", *_INT_PCM)

    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((CHANNELS, 2, SAMPLE_RATE, 0, "NONE", ""))
        wav.writeframes(normalized)
    return output.getvalue()
