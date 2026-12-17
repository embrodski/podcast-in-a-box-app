"""Minute-spaced audio alignment. Positive lag means the second recording is late."""
from __future__ import annotations

import math
import subprocess
from pathlib import Path

import numpy as np
from scipy.fft import irfft, next_fast_len, rfft
from scipy.stats import theilslopes

RATE = 8000
MAX_SLOPE = 0.002


def sample(path: Path, start: float, seconds: float) -> np.ndarray:
    cmd = [
        "ffmpeg", "-v", "error", "-xerror", "-ss", str(start), "-i", str(path),
        "-map", "0:a:0", "-vn", "-t", str(seconds), "-ac", "1", "-ar", str(RATE),
        "-f", "f32le", "pipe:1",
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return np.frombuffer(result.stdout, dtype="<f4")


def correlate(reference, other, radius):
    """Band-limited GCC-PHAT with an absolute peak to handle reversed polarity."""
    n = min(len(reference), len(other))
    if n < RATE // 2:
        return 0.0, 0.0
    x, y = reference[:n], other[:n]
    if min(x.std(), y.std()) < 1e-6:
        return 0.0, 0.0
    limit = min(round(radius * RATE), n // 2)
    size = next_fast_len(n + limit + 1)
    spectrum = rfft(y, size) * rfft(x, size).conj()
    spectrum /= np.maximum(np.abs(spectrum), 1e-10)
    spectrum[:round(140 * size / RATE)] = 0
    spectrum[round(3600 * size / RATE):] = 0
    correlation = irfft(spectrum, size)
    peaks = np.abs(np.r_[correlation[-limit:], correlation[:limit + 1]])
    peak = int(np.argmax(peaks))
    strength = peaks[peak] / max(float(np.sqrt(np.mean(peaks ** 2))), 1e-10)
    return (peak - limit) / RATE, float(strength)


def measure(reference, other, duration, center):
    for width, radius in ((5, 1), (20, 8)):
        length = min(width, duration)
        start = max(0, min(center - length / 2, duration - length))
        lag, score = correlate(sample(reference, start, length), sample(other, start, length), radius)
        if score >= 8:
            break
    return dict(time=center, lag=lag, score=score, window=length, reliable=score >= 8)


def checkpoints(duration, camera=False):
    if duration <= 5:
        return [duration / 2]
    if camera:
        return [2.5, duration / 2, duration - 2.5]
    times = [2.5, *range(60, math.ceil(duration - 2.5), 60)]
    if duration - 2.5 - times[-1] >= 2:
        times.append(duration - 2.5)
    return times


def fit(rows, checks, tolerance, *, camera=False):
    good = [r for r in rows if r["reliable"]]
    # Reject isolated timing peaks only when their immediate neighbours agree.
    for left, row, right in zip(good, good[1:], good[2:]):
        if (not camera and len(good) >= 5
                and abs(left["lag"] - right["lag"]) < tolerance
                and min(abs(row["lag"] - v["lag"]) for v in (left, right)) > 2 * tolerance):
            row["reliable"] = False
            row["outlier"] = True
    good = [r for r in good if r["reliable"]]
    validation = [r for r in checks if r["reliable"]]
    reliable = len(good) >= math.ceil(len(rows) * 0.6)
    if len(rows) >= 3:
        span = rows[-1]["time"] - rows[0]["time"]
        reliable = reliable and good[-1]["time"] - good[0]["time"] >= span * 0.5
    if checks:
        reliable = reliable and len(validation) >= math.ceil(len(checks) / 2)
    lags = [r["lag"] for r in good] or [0.0]
    shift = (min(lags) + max(lags)) / 2
    slope = 0.0

    def error(offset, rate):
        return max((abs(r["lag"] - offset - rate * r["time"])
                    for r in good + validation), default=0.0)

    if camera and error(0, 0) <= tolerance:
        shift = 0.0
    if not camera and error(shift, 0) > tolerance and len(good) >= 3:
        times = [r["time"] for r in good]
        rate = float(theilslopes(lags, times).slope)
        residuals = [v - rate * t for v, t in zip(lags, times)]
        offset = (min(residuals) + max(residuals)) / 2
        if abs(rate) <= MAX_SLOPE and error(offset, rate) < error(shift, 0):
            slope, shift = rate, offset
    worst = error(shift, slope)
    return dict(lag=shift, slope=slope, max_error_ms=worst * 1000,
                review=not reliable or worst > tolerance, measurements=rows, verification=checks)


def analyze(reference, other, duration, tolerance, *, camera=False):
    times = checkpoints(duration, camera)
    rows = [measure(reference, other, duration, t) for t in times]
    mids = [(a + b) / 2 for a, b in zip(times, times[1:]) if b - a >= 10]
    checks = []
    if not camera and mids:
        for i in np.linspace(0, len(mids) - 1, min(len(mids), 12), dtype=int):
            checks.append(measure(reference, other, duration, mids[i]))
    return fit(rows, checks, tolerance, camera=camera)

