from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit

from botka.services.jingle_audio import CHANNELS, MAX_SECONDS, SAMPLE_RATE, prepare_jingle

logger = logging.getLogger(__name__)

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_TIMESTAMP = re.compile(r"[0-9]{1,6}(?::[0-5]?[0-9]){0,2}(?:\.[0-9]{1,3})?")
_YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
_MAX_CLIP_BYTES = MAX_SECONDS * SAMPLE_RATE * CHANNELS * 2 + 65_536


class YouTubeDownloadError(RuntimeError):
    pass


def youtube_video_id(link: str) -> str | None:
    link = link.strip()
    try:
        url = urlsplit(link if "://" in link else f"https://{link}")
    except ValueError:
        return None
    if url.scheme not in ("https", "http"):
        return None

    host = url.netloc.lower()
    path = url.path.rstrip("/")
    if host == "youtu.be":
        video_id = path.removeprefix("/")
    elif host in _YOUTUBE_HOSTS and path == "/watch":
        video_id = parse_qs(url.query).get("v", [""])[0]
    elif host in _YOUTUBE_HOSTS and path.startswith(("/shorts/", "/live/", "/embed/")):
        video_id = path.split("/", 2)[2]
    else:
        return None
    return video_id if _VIDEO_ID.fullmatch(video_id) else None


def parse_timestamp(text: str) -> int | None:
    """Read seconds, MM:SS, or HH:MM:SS as milliseconds."""
    text = text.strip()
    if not _TIMESTAMP.fullmatch(text):
        return None
    whole, _, fraction = text.partition(".")
    seconds = 0
    for field in whole.split(":"):
        seconds = seconds * 60 + int(field)
    return seconds * 1000 + int(fraction.ljust(3, "0"))


def prepare_youtube_jingle(video_id: str, start_ms: int, end_ms: int) -> bytes:
    if not _VIDEO_ID.fullmatch(video_id) or not (
        0 <= start_ms < end_ms <= start_ms + MAX_SECONDS * 1000
    ):
        raise YouTubeDownloadError("Invalid YouTube clip selection")

    start = f"{start_ms / 1000:.3f}"
    end = f"{end_ms / 1000:.3f}"
    with TemporaryDirectory(prefix="botka-jingle-") as directory:
        clip = Path(directory) / "clip.wav"
        command = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--no-plugin-dirs",
            "--no-playlist",
            "--use-extractors",
            "youtube",
            "--match-filters",
            f"!is_live & duration>=?{end}s",
            "--socket-timeout",
            "15",
            "--format",
            "bestaudio/best",
            "--download-sections",
            f"*{start}-{end}",
            "--downloader",
            "ffmpeg",
            "--force-keyframes-at-cuts",
            "--downloader-args",
            "ffmpeg_i:-rw_timeout 15000000",
            "--downloader-args",
            f"ffmpeg_o:-vn -sn -dn -c:a pcm_s16le -ar {SAMPLE_RATE} -ac {CHANNELS} "
            f"-f wav -fs {_MAX_CLIP_BYTES}",
            "--fixup",
            "never",
            "--quiet",
            "--output",
            str(clip),
            "--",
            f"https://www.youtube.com/watch?v={video_id}",
        ]
        try:
            with subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=os.name == "posix",
            ) as download:
                try:
                    _, stderr = download.communicate(timeout=60)
                except subprocess.TimeoutExpired:
                    # FFmpeg and the JS runtime can outlive yt-dlp itself.
                    if os.name == "posix":
                        os.killpg(download.pid, signal.SIGKILL)
                    else:
                        download.kill()
                    raise
                if download.returncode:
                    logger.debug("yt-dlp failed: %s", stderr.decode(errors="replace"))
                    raise YouTubeDownloadError(f"yt-dlp exited with {download.returncode}")
            with clip.open("rb") as file:
                audio = file.read(_MAX_CLIP_BYTES + 1)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise YouTubeDownloadError("Could not download the YouTube clip") from exc

    if not audio or len(audio) > _MAX_CLIP_BYTES:
        raise YouTubeDownloadError("Invalid YouTube clip size")
    return prepare_jingle(audio)
