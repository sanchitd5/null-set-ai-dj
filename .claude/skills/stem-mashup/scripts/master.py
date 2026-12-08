"""Mastering for stem-mashup: one static gain to an integrated-LUFS target, then a
transparent true-peak limiter, verified on the decoded mp3.

    master_mix(mix, out_path)  -> report dict   (writes OUT.flac 24-bit + OUT.mp3 320k)

Why not ffmpeg loudnorm: with TP below the signal's peak it falls back to dynamic mode
(3 s gain riding), which pumps across the very transitions QA measures.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import numpy as np

SR = 44100
TARGET_LUFS = -9.5
CEILING_DBTP = -1.0          # on the DECODED mp3
LOOKAHEAD_S = 0.005
RELEASE_S = 0.080
_BLK = 8                     # envelope block (samples) for the release stage


def _k(y: np.ndarray) -> np.ndarray:
    import qa
    return np.stack([qa.kweight(c) for c in y])


def _blocks(k: np.ndarray, win: float, hop: float) -> np.ndarray:
    """Loudness (LUFS) of sliding windows of the K-weighted signal."""
    w, h = int(win * SR), int(hop * SR)
    n = max(1, (k.shape[1] - w) // h + 1)
    p = np.square(k).astype(np.float64)
    cs = np.concatenate([np.zeros((p.shape[0], 1)), np.cumsum(p, axis=1)], axis=1)
    i0 = np.arange(n) * h
    ms = (cs[:, np.minimum(i0 + w, p.shape[1])] - cs[:, i0]) / w
    return -0.691 + 10 * np.log10(ms.sum(0) + 1e-12)


def integrated_lufs(y: np.ndarray) -> float:
    """ITU-R BS.1770-4 / EBU R128 gated integrated loudness (400 ms blocks, 75 % overlap)."""
    k = _k(y)
    w, h = int(0.4 * SR), int(0.1 * SR)
    n = max(1, (k.shape[1] - w) // h + 1)
    p = np.square(k).astype(np.float64)
    cs = np.concatenate([np.zeros((p.shape[0], 1)), np.cumsum(p, axis=1)], axis=1)
    i0 = np.arange(n) * h
    ms = (cs[:, np.minimum(i0 + w, p.shape[1])] - cs[:, i0]) / w          # per channel mean square
    z = ms.sum(0)
    lk = -0.691 + 10 * np.log10(z + 1e-12)
    keep = lk > -70.0
    if not keep.any():
        return -70.0
    rel = -0.691 + 10 * np.log10(z[keep].mean()) - 10.0
    keep &= lk > rel
    return float(-0.691 + 10 * np.log10(z[keep].mean() + 1e-12)) if keep.any() else -70.0


def loudness_range(y: np.ndarray) -> float:
    """EBU R128 / Tech 3342 LRA: 3 s short-term blocks, -70 abs gate, -20 LU relative gate,
    95th minus 10th percentile."""
    st = _blocks(_k(y), 3.0, 1.0)
    st = st[st > -70.0]
    if not len(st):
        return 0.0
    z = 10 ** ((st + 0.691) / 10)
    rel = -0.691 + 10 * np.log10(z.mean()) - 20.0
    st = st[st > rel]
    return float(np.percentile(st, 95) - np.percentile(st, 10)) if len(st) > 1 else 0.0


def true_peak_db(y: np.ndarray) -> float:
    from scipy.signal import resample_poly
    return float(20 * np.log10(max(float(np.abs(resample_poly(c, 4, 1)).max()) for c in y) + 1e-12))


def limit_true_peak(y: np.ndarray, ceiling_db: float) -> tuple[np.ndarray, dict]:
    """Linked-stereo lookahead limiter driven by the 4x oversampled peak, so inter-sample
    overs are caught. Gain = needed reduction, held across the lookahead window and smoothed
    over it (smooth attack that always lands before the peak), then released exponentially.
    Reduction is only ever deeper than needed, never shallower: ceiling holds by construction."""
    from scipy.ndimage import maximum_filter1d, uniform_filter1d
    from scipy.signal import resample_poly
    ceil = 10 ** (ceiling_db / 20)
    n = y.shape[1]
    peak4 = np.max(np.abs(resample_poly(y, 4, 1, axis=1)), axis=0)           # 4x rate
    peak = np.maximum(peak4[:n * 4].reshape(n, 4).max(1), 1e-9)               # per base sample
    r = np.maximum(0.0, 1.0 - ceil / peak)                                    # needed reduction (0..1)
    L = max(3, int(LOOKAHEAD_S * SR))
    r = maximum_filter1d(r, size=2 * L + 1)                                   # hold across lookahead
    r = uniform_filter1d(r, size=L, mode="nearest")                           # smooth attack
    # (held over 2L+1, averaged over L: every sample's value >= the need of any peak within L/2)
    nb = (n + _BLK - 1) // _BLK
    pad = np.pad(r, (0, nb * _BLK - n))
    rb = pad.reshape(nb, _BLK).max(1)
    rb = np.maximum(rb, np.maximum(np.r_[rb[1:], 0], np.r_[0, rb[:-1]]))      # dilate: interp stays >= need
    a = np.exp(-_BLK / (RELEASE_S * SR))
    out = np.empty_like(rb)
    cur = 0.0
    for i, v in enumerate(rb):                                                # leaky max-hold
        cur = v if v > cur * a else cur * a
        out[i] = cur
    env = np.interp(np.arange(n) / _BLK - 0.5, np.arange(nb), out)
    env = np.maximum(env, r)                                                  # never below the need
    g = (1.0 - env).astype(np.float32)
    yo = y * g
    gr_db = -20 * np.log10(np.maximum(g, 1e-6))
    return yo, {"max_gain_reduction_db": round(float(gr_db.max()), 2),
                "mean_gain_reduction_db": round(float(gr_db.mean()), 3),
                "pct_time_limiting_gt_1db": round(float((gr_db > 1.0).mean() * 100), 2)}


def _hpf(y: np.ndarray, hz: float) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt
    return sosfiltfilt(butter(4, hz, "hp", fs=SR, output="sos"), y, axis=1).astype(np.float32)


def _decode(path: Path) -> np.ndarray:
    import librosa
    y, _ = librosa.load(str(path), sr=SR, mono=False)
    return np.atleast_2d(y)


def _encode(y: np.ndarray, flac: Path, mp3: Path | None) -> None:
    from scipy.io import wavfile
    with tempfile.TemporaryDirectory() as d:
        wav = Path(d) / "m.wav"
        wavfile.write(wav, SR, y.T.astype(np.float32))
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-ar", str(SR), "-c:a", "flac",
                        "-sample_fmt", "s32", "-bits_per_raw_sample", "24", str(flac)], check=True)
    if mp3 is not None:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(flac), "-c:a", "libmp3lame", "-b:a", "320k",
                        "-q:a", "0", str(mp3)], check=True)


def master_mix(mix: np.ndarray, out: Path, target: float = TARGET_LUFS) -> dict:
    """mix (2, n) float -> OUT.flac (24-bit master) [+ OUT.mp3 / OUT.wav encoded from it].
    Integrated LUFS -> `target` by one static gain, true-peak ceiling checked on the decode."""
    out.parent.mkdir(parents=True, exist_ok=True)
    flac = out.with_suffix(".flac")
    x = _hpf(mix, 25.0)
    x = x / max(float(np.abs(x).max()), 1e-9) * 0.5          # headroom; the static gain below sets level
    lufs0 = integrated_lufs(x)
    ceiling = CEILING_DBTP - 0.02
    gain_db = target - lufs0
    mp3 = out if out.suffix.lower() == ".mp3" else None
    for attempt in range(6):
        # the limiter shaves loudness: raise the static gain until the limited result sits on target
        for _ in range(4):
            y, lim = limit_true_peak(x * 10 ** (gain_db / 20), ceiling)
            got = integrated_lufs(y)
            if abs(got - target) <= 0.05:
                break
            gain_db += target - got
        _encode(y, flac, mp3)
        tp = true_peak_db(_decode(mp3 if mp3 is not None else flac))
        tp_flac = true_peak_db(_decode(flac))
        worst = max(tp, tp_flac)
        if worst <= CEILING_DBTP - 0.005:                     # both files clear -1.0 dBTP with margin
            break
        ceiling -= (worst - CEILING_DBTP) + 0.05              # mp3 inter-sample overs: back the ceiling off
    if out.suffix.lower() not in (".mp3", ".flac"):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(flac), "-c:a", "pcm_s24le", str(out)], check=True)
    fl = _decode(flac)
    return {"lossless": str(flac), "static_gain_db": round(gain_db, 2),
            "integrated_lufs": round(integrated_lufs(fl), 2), "lra_lu": round(loudness_range(fl), 2),
            "true_peak_dbtp_flac": round(tp_flac, 2),
            "true_peak_dbtp_decoded": round(tp, 2), "limiter_ceiling_db": round(ceiling, 2),
            "limiter": lim}
