"""CPU speech recognition, with local Silero segmentation and SenseVoice."""

import hashlib
import os
import re
import tempfile
import wave
from importlib.metadata import distribution
from pathlib import Path

from settings import HOME

BASE = "https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/2365baeacb507f821a0c8120fcee3d484dba7a07/"
FILES = {
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "LICENSE": "221c6df10b0931a5629adad671ea48fb7747e034c414b6d2bfa275bc3dd4ea17",
}


def prepare():
    home = HOME / "sense"
    home.mkdir(parents=True, exist_ok=True)
    for name, digest in FILES.items():
        target = home / name
        if target.exists() and (
            name != "model.int8.onnx" or target.stat().st_size == 239233841
        ):
            continue
        import requests

        for host in ("huggingface.co", "hf-mirror.com"):
            tmp = None
            try:
                with requests.get(
                    BASE.replace("huggingface.co", host) + name,
                    timeout=(10, 60),
                    stream=True,
                ) as r:
                    r.raise_for_status()
                    h = hashlib.sha256()
                    with tempfile.NamedTemporaryFile(delete=False) as f:
                        tmp = Path(f.name)
                        for block in r.iter_content(262144):
                            h.update(block)
                            f.write(block)
                    if h.hexdigest() != digest:
                        raise ValueError("model hash mismatch")
                    tmp.replace(target)
                    break
            except Exception:
                if host == "hf-mirror.com":
                    raise
            finally:
                if tmp:
                    tmp.unlink(missing_ok=True)
    return home


def models():
    import sherpa_onnx as so

    home = prepare()
    cfg = so.VadModelConfig()
    cfg.silero_vad.model = str(
        distribution("silero-vad").locate_file("silero_vad/data/silero_vad.onnx")
    )
    cfg.sample_rate = 16000
    cfg.silero_vad.min_silence_duration = 0.35
    cfg.silero_vad.min_speech_duration = 0.17
    cfg.silero_vad.max_speech_duration = 16
    cfg.silero_vad.threshold = 0.38
    vad = so.VoiceActivityDetector(cfg, buffer_size_in_seconds=50)
    rec = so.OfflineRecognizer.from_sense_voice(
        model=str(home / "model.int8.onnx"),
        tokens=str(home / "tokens.txt"),
        num_threads=min(4, os.cpu_count() or 2),
        use_itn=True,
    )

    return vad, rec


def transcribe(
    path, window=None, quick=False, on_row=None, timing=None, *, origin=0, engines=None
):
    import numpy as np

    vad, rec = engines or models()
    result = []
    with wave.open(str(path), "rb") as audio:
        total = audio.getnframes() / 16000
        offset = int(window[0] * 16000) if window else 0
        end = (
            min(audio.getnframes(), int(window[1] * 16000))
            if window
            else audio.getnframes()
        )
        samples = None
        if quick and total > 600 and not window:
            samples = iter(np.linspace(0, end - 14 * 16000, 12, dtype=int).tolist())
        while offset < end:
            if samples is not None:
                offset = next(samples, None)
                if offset is None:
                    break
            audio.setpos(offset)
            x = (
                np.frombuffer(
                    audio.readframes(
                        min(end - offset, (14 if samples else 16) * 16000)
                    ),
                    dtype="<i2",
                ).astype(np.float32)
                / 32768
            )
            cut = len(x)
            if not cut:
                raise RuntimeError("临时音频提前结束，无法完成转写")
            if cut == 16 * 16000:
                power = np.mean(x.reshape(-1, 320) ** 2, axis=1)
                smooth = np.convolve(power, np.ones(5), mode="same")
                cut = (400 + int(np.argmin(smooth[400:700]))) * 320 + 160
            data = x[:cut]
            start = origin + offset / 16000
            offset += cut
            if len(data) < 1600 or np.max(np.abs(data)) < 0.002:
                continue
            vad.reset()
            for i in range(0, len(data), 512):
                vad.accept_waveform(data[i : i + 512])
            vad.flush()
            if vad.empty():
                continue
            st = rec.create_stream()
            st.accept_waveform(16000, np.pad(data, 1600))
            rec.decode_stream(st)
            line = re.sub(r"<\|.*?\|>", "", st.result.text).strip()
            if line:
                result.append(
                    [round(start, 2), round(origin + offset / 16000, 2), line]
                )
                if timing is not None:
                    # ASR time is relative to the segment including 100 ms of left padding.
                    words = st.result.tokens
                    stamps = st.result.timestamps
                    cursor = 0
                    offsets = []
                    if len(words) == len(stamps):
                        for token, t in zip(words, stamps):
                            token = token.replace("▁", " ").strip()
                            if not token:
                                continue
                            pos = line.find(token, cursor)
                            if pos < 0:
                                continue
                            cursor = pos + len(token)
                            offsets.append(
                                [
                                    pos,
                                    cursor,
                                    round(
                                        min(
                                            origin + offset / 16000,
                                            start + max(0, t - 0.1),
                                        ),
                                        3,
                                    ),
                                ]
                            )
                    if offsets:
                        timing[str(result[-1][0])] = offsets
                if on_row:
                    on_row(result[-1])
    return total, result
