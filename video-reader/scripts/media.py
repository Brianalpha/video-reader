from __future__ import annotations

import re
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


def extract_audio(source: Path, target: Path, window=None) -> Path:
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
        *(["-ss", str(window[0])] if window else []),
        "-i",
        str(source),
        *(["-t", str(window[1] - window[0])] if window else []),
        "-vn",
        "-af",
        "aresample=16000:async=1:first_pts=0",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-acodec",
        "pcm_s16le",
        str(target),
    ]
    if (
        window
        and shutil.disk_usage(target.parent).free
        < (window[1] - window[0]) * 32000 + 8 * 1024**2
    ):
        raise RuntimeError("临时目录剩余空间不足")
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


def embedded(source: Path, info=None, language="auto"):
    from source import decode, lang_code, usable_subs

    info = info if info is not None else {}
    probe = subprocess.run(
        [
            ffmpeg_path(),
            "-nostdin",
            "-hide_banner",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(source),
        ],
        capture_output=True,
        check=False,
        timeout=15,
    )
    choices = []
    for line in probe.stderr.decode("utf8", "replace").splitlines():
        stream = re.search(
            r"Stream #0:(\d+)(?:\[[^\]]+\])?(?:\(([^)]+)\))?: Subtitle:", line
        )
        if not stream:
            continue
        tag = stream[2] or "und"
        code = lang_code(tag)
        if language not in ("auto", "original") and code != language:
            continue
        rank = 0 if language == "original" else {"zh": 0, "en": 1}.get(code, 2)
        choices.append((rank, "(default)" not in line, int(stream[1]), tag))
    for _, _, idx, tag in sorted(choices):
        rows = decode_track(source, idx, decode)
        if usable_subs(rows, info.get("seconds")):
            info["caption"] = f"内嵌字幕 · {tag}"
            return rows
    return []


def decode_track(source, idx, decode):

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
                f"0:{idx}",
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
