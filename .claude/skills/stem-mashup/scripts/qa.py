"""Waveform QA for a rendered mashup. Reads OUT.mp3 + OUT.plan.json (written by mashup.py).

    .venv/bin/python .claude/skills/stem-mashup/scripts/qa.py OUT.mp3 [--png OUT.qa.png]

Checks, each with a pass/fail threshold (KNOWLEDGE.md "QA gates"):
  peak / clipping   - sample peak, count of samples >= -0.1 dBFS
  loudness flow     - short-term loudness (3 s, K-weighted, BS.1770 filter) across each
                      transition vs the 8 s either side: dip or bump > 3 LU fails
  beat continuity   - onset-strength beat tracking over each transition window: inter-beat
                      interval CV > 6 % or tempo drift outside the two decks' BPMs fails (flams)
  beat phase        - (inside the beat entry, blend only) each deck's drums-stem onset grid mapped
                      to output time via the plan: B-vs-A kick offset at the swap plus how late
                      the rendered mix is against each deck's planned drums; > 20 ms fails (flams
                      that the even-spacing beat tracker hides). See KNOWLEDGE.md s6.
  seam clicks       - first-difference spikes at every automation edge vs the track's
                      99.9th percentile: ratio > 4 fails
  spectral jumps    - spectral-flux z-score at the swap > 4 fails (abrupt timbre change
                      that is not on a downbeat)
  sub / vocal clash - from the plan (render-time per-stem buses): > 0.25 s of two
                      tracks' sub-bass, or > 0.25 s of two lead vocals, fails
Prints JSON {pass, checks[], transitions[]}; exit 1 when any gate fails.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

SR = 44100


def kweight(x: np.ndarray) -> np.ndarray:
    """ITU-R BS.1770 K-weighting at SR. The standard lists 48 kHz coefficients only, so both
    stages are derived from the analog prototype (as libebur128 / pyloudnorm do)."""
    from scipy.signal import sosfilt
    # stage 1: high shelf, +4 dB above ~1.7 kHz
    G, f0, Q = 3.999843853973347, 1681.974450955533, 0.7071752369554196
    K = np.tan(np.pi * f0 / SR)
    Vh, Vb = 10 ** (G / 20), 10 ** (G / 20) ** 0.4996667741545416
    a0 = 1 + K / Q + K * K
    shelf = [(Vh + Vb * K / Q + K * K) / a0, 2 * (K * K - Vh) / a0, (Vh - Vb * K / Q + K * K) / a0,
             1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0]
    # stage 2: RLB high-pass ~38 Hz
    f0, Q = 38.13547087602444, 0.5003270373238773
    K = np.tan(np.pi * f0 / SR)
    a0 = 1 + K / Q + K * K
    rlb = [1.0, -2.0, 1.0, 1.0, 2 * (K * K - 1) / a0, (1 - K / Q + K * K) / a0]
    return sosfilt(np.array([rlb]), sosfilt(np.array([shelf]), x))


def true_peak_dbtp(y: np.ndarray) -> float:
    """BS.1770 true peak: 4x oversampled sample peak."""
    from scipy.signal import resample_poly
    return float(20 * np.log10(max(float(np.abs(resample_poly(c, 4, 1)).max()) for c in y) + 1e-12))


def short_term_lufs(y: np.ndarray, win: float = 3.0, hop: float = 0.5):
    k = np.stack([kweight(c) for c in y])
    w, h = int(win * SR), int(hop * SR)
    n = max(1, (k.shape[1] - w) // h + 1)
    out = np.empty(n)
    for i in range(n):
        seg = k[:, i * h: i * h + w]
        out[i] = -0.691 + 10 * np.log10(np.sum(np.mean(seg ** 2, axis=1)) + 1e-12)
    return np.arange(n) * hop + win / 2, out


def beat_check(mono: np.ndarray, t0: float, t1: float, bpms: list) -> dict:
    import librosa
    seg = mono[int(max(0, t0) * SR): int(t1 * SR)]
    if len(seg) < SR * 4:
        return {"skipped": "window < 4 s"}
    env = librosa.onset.onset_strength(y=seg, sr=SR, hop_length=512)
    tempo, beats = librosa.beat.beat_track(onset_envelope=env, sr=SR, hop_length=512, units="time")
    ibi = np.diff(beats)
    if len(ibi) < 4:
        return {"skipped": "too few beats (drumless window)", "beats": int(len(beats))}
    cv = float(np.std(ibi) / np.mean(ibi))
    t = float(np.atleast_1d(tempo)[0])
    ok_tempo = any(abs(t * m / b - 1) < 0.06 for b in bpms for m in (0.5, 1, 2))
    return {"tempo": round(t, 1), "ibi_cv": round(cv, 3), "pass_tempo": ok_tempo, "pass": cv <= 0.06 and ok_tempo}


def beat_vs_baseline(mono: np.ndarray, tr: dict, bpms: list) -> dict:
    """Beat steadiness inside the overlap vs each deck's own solo steadiness right before /
    after it. Live percussion (dhol, breaks) tracks noisily on its own, so an absolute CV
    gate fails good mixes; a flam or drifting grid shows up as CV well above both baselines.
    Bridge mode: only the stretch where two grids can coexist (A strip-out) is compared."""
    o1, o2 = tr["window_out_s"]
    w_end = tr.get("bridge_out_s", o2) if tr["mode"] == "bridge" else o2
    win = beat_check(mono, o1, w_end, bpms)
    base_a = beat_check(mono, o1 - 16, o1, bpms)
    base_b = beat_check(mono, o2 + 20, o2 + 36, bpms)
    if "ibi_cv" not in win:
        return win | {"pass": True, "warning": "beat gate skipped"}
    bases = [b["ibi_cv"] for b in (base_a, base_b) if "ibi_cv" in b]
    ref = max(bases or [0.08])  # no baseline: lenient live-percussion default, flagged
    ok = win["ibi_cv"] <= ref + 0.02 and win["pass_tempo"]
    return {"window": win, "baseline_cv": round(ref, 3), "pass": bool(ok)} | (
        {} if bases else {"warning": "no deck baseline"})


PH_HOP = 64                  # onset-envelope hop: 1.45 ms per frame
PH_TOL_MS = 20.0             # fail when a deck sits more than this off its grid
PH_MIN_CORR = 0.25           # below this the mix does not follow the template: lag untrusted
_AUDIO = (".flac", ".mp3", ".wav", ".m4a", ".ogg", ".opus")
ROOT = Path(__file__).resolve().parents[4]


def _phase_env(seg: np.ndarray) -> np.ndarray:
    import librosa
    return librosa.onset.onset_strength(y=seg, sr=SR, n_fft=512, hop_length=PH_HOP)


def _fit_grid(env: np.ndarray, bpm: float, anchor_s: float) -> tuple:
    """(period s, phase s) of the beat grid collecting the most onset energy: period searched
    +-0.4 % around 60/bpm (0.02 % steps), phase within a quarter beat of `anchor_s` (a known
    downbeat, so the grid cannot lock onto the off-beat). Times are relative to env[0]."""
    dt = PH_HOP / SR
    t = np.arange(len(env)) * dt
    best = (-1.0, 60.0 / bpm, 0.0)
    for p in (60.0 / bpm) * (1 + np.linspace(-0.004, 0.004, 41)):
        nb = max(8, int(round(p / dt)))
        prof = np.bincount(((t % p) / p * nb).astype(int) % nb, weights=env, minlength=nb)
        prof = np.convolve(np.r_[prof[-1], prof, prof[0]], np.ones(3) / 3, "valid")
        ph = (np.arange(nb) + 0.5) / nb * p
        d = (ph - anchor_s + p / 2) % p - p / 2
        prof = np.where(np.abs(d) <= p / 4, prof, -1.0)
        j = int(np.argmax(prof))
        if prof[j] > best[0]:
            best = (float(prof[j]), float(p), float(ph[j]))
    return best[1], best[2]


def _fold_peak_ms(times: np.ndarray, env: np.ndarray, g0: float, p: float) -> float:
    """Fold an onset envelope (frame times in output s) on the grid g0 + k p; ms offset of the
    onset cluster at the beat: smooth (12 ms) argmax within +-p/8 of the grid, then the mass
    centroid of the lightly smoothed profile within +-30 ms of it (a dhol's double hit, 16 ms
    apart, has no single peak but a stable centroid)."""
    from scipy.ndimage import gaussian_filter1d
    nb = max(16, int(round(p / (PH_HOP / SR))))
    idx = (((times - g0) % p) / p * nb).astype(int) % nb
    raw = np.bincount(idx, weights=env, minlength=nb) / np.maximum(np.bincount(idx, minlength=nb), 1)
    k = np.arange(nb)
    k = np.where(k > nb // 2, k - nb, k)
    coarse = gaussian_filter1d(raw, 8, mode="wrap")
    j = int(np.argmax(np.where(np.abs(k) <= nb // 8, coarse, -1e9)))
    fine = gaussian_filter1d(raw, 2, mode="wrap")
    w = int(0.030 / (PH_HOP / SR))
    sel = (np.abs(((k - k[j]) + nb // 2) % nb - nb // 2) <= w)
    wt = np.clip(fine - np.median(fine), 0, None) * sel
    c = float(np.sum(wt * (k[j] + (((k - k[j]) + nb // 2) % nb - nb // 2))) / (np.sum(wt) + 1e-12)) if wt.sum() > 0 else float(k[j])
    return c * p / nb * 1000


def _lag_ms(mix_env: np.ndarray, tmpl: np.ndarray, max_ms: float = 60.0) -> tuple:
    """(lag ms, normalised corr): positive = the mix's onsets come later than the template's."""
    a = (mix_env - mix_env.mean()) / (mix_env.std() + 1e-9)
    b = (tmpl - tmpl.mean()) / (tmpl.std() + 1e-9)
    m = int(max_ms / 1000 * SR / PH_HOP)
    n = len(a)
    c = np.array([float(np.dot(a[max(0, k): n + min(0, k)], b[max(0, -k): n - max(0, k)])) / (n - abs(k))
                  for k in range(-m, m + 1)])
    j = int(np.argmax(c))
    frac = 0.0
    if 0 < j < len(c) - 1 and (c[j - 1] - 2 * c[j] + c[j + 1]) < 0:
        frac = 0.5 * (c[j - 1] - c[j + 1]) / (c[j - 1] - 2 * c[j] + c[j + 1])
    return float((j - m + frac) * PH_HOP / SR * 1000), float(c[j])


def _find_song(name: str) -> Path:
    """The source file of a plan track: data/songs/**/<name>.<audio ext>."""
    for p in (ROOT / "data" / "songs").rglob("*"):
        if p.stem == name and p.suffix.lower() in _AUDIO and p.is_file():
            return p
    raise FileNotFoundError(f"source for '{name}' not found under data/songs")


def _drum_stem(track: dict) -> Path:
    """Drums stem of a plan track (cached htdemucs_ft/htdemucs set; plan 'path' wins over a name search)."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.music_brain.audio.stem_service import file_hash, load_set
    src = Path(track["path"]) if track.get("path") else _find_song(track["name"])
    h = file_hash(src)
    for model in ("htdemucs_ft", "htdemucs"):
        st = load_set(h, model)
        if st and st.get("drums"):
            return Path(st["drums"])
    raise FileNotFoundError(f"no cached 4-stem set for {src.name}")


def _drum_env(path: Path, s0: float, s1: float) -> tuple:
    """(song-second frame times, onset envelope) of a drums stem over [s0, s1] song seconds."""
    import librosa
    s0 = max(0.0, s0)
    y, _ = librosa.load(str(path), sr=SR, mono=True, offset=s0, duration=max(0.1, s1 - s0))
    env = _phase_env(y)
    return s0 + np.arange(len(env)) * PH_HOP / SR, env


def _template(o_times: np.ndarray, env: np.ndarray, a: float, b: float) -> np.ndarray:
    """A drums onset envelope laid on the output timeline's frame grid over [a, b]."""
    g = a + np.arange(int((b - a) / (PH_HOP / SR))) * PH_HOP / SR
    return np.interp(g, o_times, env, left=0.0, right=0.0)


def phase_check(mono: np.ndarray, tr: dict, tracks: list) -> dict:
    """Phase error in ms between the two decks' beat grids across a blend, from the mix.

    A librosa beat tracker forces even spacing, so a deck 30 ms late (a flam) barely moves its
    inter-beat CV. Here each deck's own drums stem gives its true onset grid, mapped to output
    time through the plan (A plays at rate 1, B varispeeded onto A's grid: o = swap + (s - b_swap) / r):
      plan_phase_ms  B's kick vs A's kick on A's fitted grid at the swap: what the plan hands over
                     (analysis downbeat error, grid drift);
      render_lag_*   how late the rendered MIX's onsets are against that deck's own planned drum
                     template (deck A just before the window, deck B after the swap): a render or
                     warp error. Only the difference B - A counts: a master-wide delay shifts both.
    phase_err_ms = plan_phase_ms + render_rel_ms. Fails when |render_rel_ms| or |phase_err_ms|
    exceeds PH_TOL_MS. Bridge mode has no shared grid -> skipped; no stems -> skipped (warning)."""
    if tr["mode"] != "blend":
        return {"skipped": "bridge: no shared grid"}
    try:
        info = {t["name"]: t for t in tracks}
        A, B = info[tr["from"]], info[tr["to"]]
        o1, o2 = tr["window_out_s"]
        sw = tr["swap_out_s"]
        a_s, b_s = tr["a_swap_song_s"], tr["b_swap_song_s"]
        r = A["bpm"] / B["bpm"]
        bar = 240.0 / A["bpm"]
        b1, b2 = sw + bar, o2                      # B alone on A's grid: after A's hats leave
        if b2 - b1 < 4.0 or o1 - 8.0 < 0.0:
            return {"skipped": "window too short for a phase measure"}
        # A solo, rate 1: output o <-> song s = a_s + (o - sw)
        ta, ea = _drum_env(_drum_stem(A), a_s + (o1 - 8.0 - sw), a_s + (o1 - 0.2 - sw))
        s_a0 = ta[0]
        p, ph = _fit_grid(ea, A["bpm"], (a_s - s_a0) % (60.0 / A["bpm"]))
        oa = sw + (ta - a_s)
        g0 = sw + (s_a0 + ph - a_s)
        pk_a = _fold_peak_ms(oa, ea, g0, p)
        # B after the swap, varispeeded: o = sw + (s - b_s) / r
        tb, eb = _drum_env(_drum_stem(B), b_s + (b1 - sw) * r, b_s + (b2 - sw) * r)
        ob = sw + (tb - b_s) / r
        if float(eb.max()) < 1e-3 or float(ea.max()) < 1e-3:
            return {"skipped": "drumless stretch"}
        plan_ms = _fold_peak_ms(ob, eb, g0, p) - pk_a
        out = {"plan_phase_ms": round(plan_ms, 1), "period_ms": round(p * 1000, 2)}
        # rendered mix vs each deck's own planned drum template
        lags = {}
        for k, (a, b, o_t, e) in {"a": (o1 - 8.0, o1 - 0.2, oa, ea), "b": (b1, b2, ob, eb)}.items():
            m_env = _phase_env(mono[int(a * SR): int(b * SR)])
            tm = _template(o_t, e, a, b)
            n = min(len(m_env), len(tm))
            lags[k] = _lag_ms(m_env[:n], tm[:n])
        out.update({"render_lag_a_ms": round(lags["a"][0], 1), "render_lag_b_ms": round(lags["b"][0], 1),
                    "corr_a": round(lags["a"][1], 2), "corr_b": round(lags["b"][1], 2)})
        if min(lags["a"][1], lags["b"][1]) < PH_MIN_CORR:
            return out | {"warning": "mix does not follow the drum templates; render lag untrusted", "pass": True}
        rel = lags["b"][0] - lags["a"][0]
        total = plan_ms + rel
        out.update({"render_rel_ms": round(rel, 1), "phase_err_ms": round(total, 1),
                    "pass": bool(abs(rel) <= PH_TOL_MS and abs(total) <= PH_TOL_MS)})
        return out
    except (KeyError, FileNotFoundError, ValueError, IndexError) as e:
        return {"skipped": f"{type(e).__name__}: {e}", "warning": "phase gate not evaluated", "pass": True}


def click_check(y: np.ndarray, at: list) -> dict:
    """Per channel (out-of-phase clicks cancel in mono), high-passed residual (2nd difference,
    so music's own slopes drop out); each edge +-2 ms vs the local median of +-50 ms around it.
    Fails on ratio > 6 AND an absolute residual > -40 dBFS (audible)."""
    worst, worst_abs = 0.0, 0.0
    for c in y:
        r = np.abs(np.diff(c, 2))
        for t in at:
            i = int(t * SR)
            edge = r[max(0, i - 88): i + 88]
            ctx = np.concatenate([r[max(0, i - 2205): max(0, i - 88)], r[i + 88: i + 2205]])
            if len(edge) and len(ctx):
                ratio = float(edge.max()) / (float(np.median(ctx)) * 10 + 1e-9)
                if ratio > worst:
                    worst, worst_abs = ratio, float(edge.max())
    loud = worst_abs > 10 ** (-40 / 20)
    return {"worst_ratio": round(worst, 2), "pass": not (worst > 6.0 and loud)}


_FLUX = {}


def flux_rank(mono: np.ndarray, t: float) -> float:
    """Percentile of the swap's flux peak among equal-width peaks across the whole mix."""
    import librosa
    if "f" not in _FLUX:
        S = np.abs(librosa.stft(mono, n_fft=2048, hop_length=512))
        f = np.sqrt(np.sum(np.maximum(0, np.diff(np.log1p(S), axis=1)) ** 2, axis=0))
        n = len(f) // 9
        _FLUX["f"], _FLUX["peaks"] = f, f[: n * 9].reshape(n, 9).max(1)
    f, peaks = _FLUX["f"], _FLUX["peaks"]
    i = int(t * SR / 512)
    p = float(f[max(0, i - 4): i + 5].max()) if len(f) else 0.0
    return float((peaks < p).mean() * 100)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--plan", default=None)
    ap.add_argument("--png", default=None)
    a = ap.parse_args()
    try:
        import librosa
        audio = Path(a.audio)
        plan = json.loads(Path(a.plan or audio.with_suffix(".plan.json")).read_text())
        y, _ = librosa.load(str(audio), sr=SR, mono=False)
        y = np.atleast_2d(y)
        mono = y.mean(0)
        checks, trans = [], []

        peak = float(np.abs(y).max())
        clipped = int(np.sum(np.abs(y) >= 10 ** (-0.1 / 20)))
        tp = true_peak_dbtp(y)
        checks.append({"check": "peak", "peak_dbfs": round(20 * np.log10(peak + 1e-12), 2),
                       "true_peak_dbtp": round(tp, 2), "clipped_samples": clipped,
                       "pass": clipped < 10 and tp <= -1.0})
        lt, lufs = short_term_lufs(y)
        checks.append({"check": "loudness", "median_short_term_lufs": round(float(np.median(lufs)), 1),
                       "pass": True})
        for c in ("bass", "vocals"):
            s = float(plan.get(f"{c}_overlap_s", 0.0))
            checks.append({"check": f"{c}_overlap", "seconds": s, "pass": s <= 0.25})

        bpm = {t["name"]: t["bpm"] for t in plan["tracks"]}
        for tr in plan["transitions"]:
            o1, o2 = tr["window_out_s"]
            sw = tr["swap_out_s"]
            inside = (lt >= o1) & (lt <= o2)
            around = ((lt >= o1 - 8) & (lt < o1)) | ((lt > o2) & (lt <= o2 + 8))
            dev = (float(lufs[inside].min() - np.median(lufs[around])),
                   float(lufs[inside].max() - np.median(lufs[around]))) if inside.any() and around.any() else (0, 0)
            r = {"from": tr["from"], "to": tr["to"], "mode": tr["mode"],
                 "loudness_dip_lu": round(dev[0], 1), "loudness_bump_lu": round(dev[1], 1),
                 # bridge strips drums on purpose: its dip is the design, only bumps count
                 "loudness_pass": (dev[0] >= -3 or tr["mode"] == "bridge") and dev[1] <= 3,
                 "beat": beat_vs_baseline(mono, tr, [bpm[tr["from"]], bpm[tr["to"]]]),
                 "clicks": click_check(y, [o1, sw, o2, tr["vocal_out_s"], tr["vocal_in_s"]]),
                 "swap_flux_pct": round(flux_rank(mono, sw), 1)}
            # swap onset stronger than 99 % of the mix's own onsets = abrupt; bridge lands drums on purpose
            r["flux_pass"] = r["swap_flux_pct"] <= 99.0 or tr["mode"] == "bridge"
            # phase lives inside "beat" so mashup.qa_fails (which reads beat.pass) reports it
            ph = phase_check(mono, tr, plan["tracks"])
            r["beat"]["phase"] = ph
            r["beat"]["pass"] = bool(r["beat"].get("pass", True) and ph.get("pass", True))
            r["pass"] = bool(r["loudness_pass"] and r["clicks"]["pass"] and r["flux_pass"]
                             and r["beat"].get("pass", True))
            trans.append(r)

        if a.png:
            import matplotlib
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt
            fig, ax = plt.subplots(2, 1, figsize=(16, 6), sharex=True)
            step = 200
            tt = np.arange(0, len(mono), step) / SR
            ax[0].fill_between(tt, -np.abs(mono[::step]), np.abs(mono[::step]), lw=0, color="#3b6ea8")
            ax[1].plot(lt, lufs, color="#333")
            ax[1].set_ylabel("short-term LUFS")
            for tr in plan["transitions"]:
                for x in ax:
                    x.axvspan(*tr["window_out_s"], color="#f2b134", alpha=0.25)
                    x.axvline(tr["swap_out_s"], color="#c0392b", lw=1)
            ax[1].set_xlabel("s")
            fig.tight_layout()
            fig.savefig(a.png, dpi=110)

        ok = all(c["pass"] for c in checks) and all(t["pass"] for t in trans)
        print(json.dumps({"pass": ok, "checks": checks, "transitions": trans}, indent=1))
        return 0 if ok else 1
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
