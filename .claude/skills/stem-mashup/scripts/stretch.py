"""Key-locked time map rendering for stem-mashup (rubberband CLI, R3 engine).

    warp_keylock(y, s0, o_axis, o_keys, s_keys, formant=False) -> (2, len(o_axis)) float32

y is the song audio starting at song-second s0; the piecewise-linear map (o_keys -> s_keys,
output seconds -> song seconds) says which song second plays at each output second. Spans
at native rate are copied sample-exact; each span where the rate differs (blend window +
32-step ramp) is stretched once with one rubberband --timemap run, so pitch does not move.
"""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

import numpy as np

SR = 44100
RATE_TOL = 2e-4


def _rate_spans(o: np.ndarray, s: np.ndarray):
    """Merge consecutive keyframe segments into (first_idx, last_idx, is_native)."""
    r = np.diff(s) / np.maximum(np.diff(o), 1e-9)
    nat = np.abs(r - 1.0) < RATE_TOL
    spans, i = [], 0
    while i < len(r):
        j = i
        while j + 1 < len(r) and nat[j + 1] == nat[i]:
            j += 1
        spans.append((i, j + 1, bool(nat[i])))
        i = j + 1
    return spans


def _rubberband(seg: np.ndarray, src_f: np.ndarray, dst_f: np.ndarray, formant: bool) -> np.ndarray:
    """seg (2, n) -> (2, dst_f[-1]) via one timemap run. src_f/dst_f: frame pairs from 0."""
    from scipy.io import wavfile
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        wavfile.write(d / "in.wav", SR, seg.T.astype(np.float32))
        (d / "map.txt").write_text("".join(f"{int(a)} {int(b)}\n" for a, b in zip(src_f, dst_f)))
        total = int(dst_f[-1])
        cmd = ["rubberband", "--fine", "--centre-focus", "-q", "--timemap", str(d / "map.txt"),
               "--duration", f"{total / SR:.6f}"] + (["--formant"] if formant else []) + \
              [str(d / "in.wav"), str(d / "out.wav")]
        subprocess.run(cmd, check=True, capture_output=True)
        _, out = wavfile.read(d / "out.wav")
    out = np.asarray(out, np.float32).T
    if out.shape[1] < total:
        out = np.pad(out, ((0, 0), (0, total - out.shape[1])))
    return out[:, :total]


def warp_keylock(y: np.ndarray, s0: float, o_axis: np.ndarray, o_keys, s_keys, formant: bool = False) -> np.ndarray:
    o = np.asarray(o_keys, float)
    s = np.asarray(s_keys, float)
    n = len(o_axis)
    out = np.zeros((2, n), np.float32)
    if n == 0:
        return out
    t0 = float(o_axis[0])
    for a, b, native in _rate_spans(o, s):
        oa, ob = max(o[a], o_axis[0]), min(o[b], o_axis[-1] + 1 / SR)
        if ob <= oa:
            continue
        if native:
            # map is o -> o + (s[a]-o[a]); copy exact samples
            i_out = int(round((oa - t0) * SR))
            i_src = int(round((oa + (s[a] - o[a]) - s0) * SR))
            ln = int(round((ob - oa) * SR))
            lo = max(0, -i_src)
            seg = y[:, max(0, i_src): i_src + ln]
            dst = out[:, i_out + lo: i_out + lo + seg.shape[1]]
            dst[:, :] = seg[:, : dst.shape[1]]
            continue
        # stretched span: source range with 0.25 s of context each side so edges are not cold-started
        sa, sb = s[a], s[b]
        pad = 0.25
        s_in0 = max(sa - pad, s0)
        s_in1 = min(sb + pad, s0 + y.shape[1] / SR)
        seg = y[:, int(round((s_in0 - s0) * SR)): int(round((s_in1 - s0) * SR))]
        ks = np.array([s_in0] + list(s[a:b + 1]) + [s_in1])
        ko = np.array([o[a] - (sa - s_in0)] + list(o[a:b + 1]) + [o[b] + (s_in1 - sb)])   # context at rate 1
        src_f = np.round((ks - s_in0) * SR)
        dst_f = np.round((ko - ko[0]) * SR)
        keep = np.r_[True, np.diff(dst_f) > 0]
        keep &= np.r_[True, np.diff(src_f) > 0]
        res = _rubberband(seg, src_f[keep], dst_f[keep], formant)
        # res time 0 == output second ko[0]; slice the part inside [oa, ob)
        r0 = int(round((oa - ko[0]) * SR))
        i_out = int(round((oa - t0) * SR))
        ln = min(int(round((ob - oa) * SR)), n - i_out, res.shape[1] - r0)
        if ln > 0:
            out[:, i_out: i_out + ln] = res[:, r0: r0 + ln]
    return out
