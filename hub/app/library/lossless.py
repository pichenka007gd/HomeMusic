"""Validate FLAC frames; separately flag a persistent, unusually sharp high-frequency cutoff."""

from __future__ import annotations

import asyncio
import cmath
import math
import struct
from collections import Counter
from functools import lru_cache
from itertools import pairwise
from pathlib import Path

from app.library.probe import ProbeError, _run, ffmpeg_bin, probe

_FRAME = 4096


async def audio_fingerprint(path: Path) -> list[int]:
    rc, raw, _ = await _run(ffmpeg_bin(), "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "chromaprint",
                            "-fp_format", "raw", "-", timeout=60)
    if rc or not raw or len(raw) % 4:
        raise ProbeError("Chromaprint недоступен или не прочитал трек")
    return [p[0] for p in struct.iter_unpack("<I", raw)]


def same_recording(a: list[int], b: list[int]) -> bool:
    if min(len(a), len(b)) < 45 or min(len(set(a)), len(set(b))) < 20:
        return False
    for lag in range(-12, 13):
        x, y = max(lag, 0), max(-lag, 0)
        n = min(len(a) - x, len(b) - y)
        if n / max(len(a), len(b)) < 0.96:
            continue
        error = [(v ^ w).bit_count() for v, w in zip(a[x:x+n], b[y:y+n], strict=True)]
        bounds = (0, n // 3, 2 * n // 3, n)
        if all(sum(error[i:j]) <= (j - i) * 32 * 0.02 for i, j in pairwise(bounds)):
            return True
    return False


@lru_cache(maxsize=1)
def _fft_tables() -> tuple[list[int], list[complex], list[float]]:
    bits = _FRAME.bit_length() - 1
    order = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(_FRAME)]
    rotate = [cmath.rect(1, -math.tau * i / _FRAME) for i in range(_FRAME // 2)]
    window = [0.5 - 0.5 * math.cos(math.tau * i / (_FRAME - 1)) for i in range(_FRAME)]
    return order, rotate, window


def _cutoff(frame: bytes, sample_rate: int) -> int | None:
    order, rotate, window = _fft_tables()
    pcm = struct.unpack(f"<{_FRAME}f", frame)
    fft = [pcm[i] * window[i] for i in order]
    if max(map(abs, fft)) < 0.01:
        return None
    width = 2
    while width <= _FRAME:
        half = width // 2
        for start in range(0, _FRAME, width):
            for i, rot in enumerate(range(0, _FRAME // 2, _FRAME // width)):
                a, b = start + i, start + i + half
                left, right = fft[a], fft[b] * rotate[rot]
                fft[a], fft[b] = left + right, left - right
        width *= 2
    power = [abs(v) ** 2 for v in fft[:_FRAME // 2]]

    def band(lo: int, hi: int) -> float:
        a, b = lo * _FRAME // sample_rate, hi * _FRAME // sample_rate
        return sum(power[a:b]) / max(1, b - a)

    base = band(1000, 10000)
    for hz in range(14500, min(21001, sample_rate // 2 - 1000), 250):
        lo, near = band(hz - 1000, hz - 500), band(hz - 500, hz - 100)
        if (min(lo, near) > max(1e-7, 1e-5 * base) and 0.05 * lo < near < 20 * lo
                and max(band(hz + 200, hz + 700), band(hz + 700, hz + 1000)) < near / 1000):
            return hz
    return None


async def audit_flac(path: Path) -> int | None:
    """Return suspected cutoff (Hz), not proof of encoder or provenance. Decode failure raises ProbeError."""
    info = await probe(path)
    rate = info.sample_rate or 0
    if info.codec != "flac" or not rate or not info.duration_s:
        raise ProbeError("Файл не является читаемым FLAC")
    code, _, _ = await _run(ffmpeg_bin(), "-v", "error", "-xerror", "-err_detect", "crccheck+explode",
                            "-i", str(path), "-map", "0:a:0", "-f", "null", "-", timeout=120)
    if code:
        raise ProbeError("Повреждённые фреймы FLAC")
    if rate < 36000:
        return None
    cuts: Counter[int] = Counter()
    for point in (0.18, 0.42, 0.67, 0.84):
        code, pcm, _ = await _run(ffmpeg_bin(), "-v", "error", "-ss", str(info.duration_s * point), "-i", str(path),
                                  "-map", "0:a:0", "-af", "pan=mono|c0=c0", "-t", str(2 * _FRAME / rate),
                                  "-f", "f32le", "-", timeout=15)
        if code:
            raise ProbeError("Не удалось прочитать спектр FLAC")
        for start in range(0, len(pcm) - _FRAME * 4 + 1, _FRAME * 4):
            if hz := await asyncio.to_thread(_cutoff, pcm[start:start + _FRAME * 4], rate):
                cuts[hz] += 1
    for hz, count in cuts.most_common():
        if count + cuts[hz - 250] + cuts[hz + 250] >= 5:
            return hz
    return None
