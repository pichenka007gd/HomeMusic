"""Waveform peaks of a track for the app's seek bar: RMS per bucket from ffmpeg, cached per file version."""

from __future__ import annotations

import array
import hashlib
import json
import subprocess
from pathlib import Path

from app.config import get_settings

BUCKETS = 800
RATE = 8000


def _cache(ident: str) -> Path:
    folder = get_settings().data_dir / "waveforms"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{ident}.json"


def peaks(path: Path) -> list[float]:
    st = path.stat()
    ident = hashlib.sha1(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest()
    cached = _cache(ident)
    if cached.exists():
        try:
            data = json.loads(cached.read_text(encoding="utf-8"))
            if isinstance(data, list) and len(data) == BUCKETS:
                return [float(x) for x in data]
        except (OSError, ValueError):
            pass

    raw = subprocess.run(
        ["ffmpeg", "-v", "quiet", "-i", str(path), "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        capture_output=True, timeout=180,
    ).stdout
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if not samples:
        raise ValueError("no audio")

    step = max(1, len(samples) // BUCKETS)
    values: list[float] = []
    for i in range(BUCKETS):
        chunk = samples[i * step:(i + 1) * step]
        if not chunk:
            values.append(0.0)
            continue
        acc = 0
        for sample in chunk:
            acc += sample * sample
        values.append((acc / len(chunk)) ** 0.5 / 32768.0)

    top = max(values) or 1.0
    norm = [round(min(1.0, (v / top) ** 0.5), 3) for v in values]
    try:
        cached.write_text(json.dumps(norm), encoding="utf-8")
    except OSError:
        pass
    return norm
