from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def ffmpeg_path() -> str:
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except (ImportError, OSError, RuntimeError):
        system_ffmpeg = shutil.which("ffmpeg")
        if system_ffmpeg:
            return system_ffmpeg
        raise RuntimeError(
            "ffmpeg is unavailable; install imageio-ffmpeg or system ffmpeg"
        )


def extract_audio(source: Path, target: Path) -> Path:
    if not source.exists() or source.stat().st_size == 0:
        raise RuntimeError(f"source media is missing or empty: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        ffmpeg_path(),
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-y",
        "-i",
        str(source),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-acodec",
        "pcm_s16le",
        str(target),
    ]
    result = subprocess.run(
        command,
        check=False,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=240,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or "ffmpeg failed").strip())
    if not target.exists() or target.stat().st_size == 0:
        raise RuntimeError(
            f"ffmpeg finished but audio output is missing or empty: {target}"
        )
    return target


def embedded(source: Path):
    from source import decode

    try:
        result = subprocess.run(
            [
                ffmpeg_path(),
                "-nostdin",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-i",
                str(source),
                "-map",
                "0:s:0",
                "-f",
                "srt",
                "-",
            ],
            check=False,
            capture_output=True,
            timeout=15,
        )
        if result.returncode == 0 and result.stdout:
            return decode(result.stdout.decode("utf-8-sig"), "srt")
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
        return []
    return []
