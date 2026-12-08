"""Ensemble stem separation for stem-mashup: the repo's cached htdemucs_ft stems averaged
with a second Demucs model, so each model's bleed is independent noise and the mean cuts it.

    ensemble_stems(audio, base_stems, cache_dir, model="mdx_extra") -> {stem: Path}

The second model runs once per song (cached by audio hash under cache_dir/ensemble/<hash>/),
the averaged set is written beside it as FLAC. bleed_db() is the adoption test: vocal-stem
RMS where Whisper heard no word (lower = less bleed) against the level of the singing.

CLI:  .venv/bin/python separate.py AUDIO VOCALS_BASE.flac --cache DIR [--model mdx_extra] [--lang pa]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

SR = 44100
STEMS = ("drums", "bass", "other", "vocals")
MODELS = ("mdx_extra", "htdemucs")      # preference order; mdx_extra = different architecture


def _device() -> str:
    try:
        import torch
        if torch.cuda.is_available():
            return "cuda"
        if getattr(torch.backends, "mps", None) and torch.backends.mps.is_available():
            return "mps"
    except ImportError:
        pass
    return "cpu"


def _hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()[:16]


def _read(path: Path) -> np.ndarray:
    import soundfile as sf
    y, sr = sf.read(str(path), dtype="float32", always_2d=True)
    if sr != SR:
        raise ValueError(f"{path}: {sr} Hz, expected {SR}")
    return y.T


def run_model(audio: Path, model: str, out_dir: Path) -> Dict[str, Path]:
    """One Demucs run (float32 wav, 4 stems) -> {stem: path}; cached in out_dir."""
    stems = {s: out_dir / f"{s}.wav" for s in STEMS}
    if all(p.is_file() for p in stems.values()):
        return stems
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = out_dir / "_demucs"
    cmd = [sys.executable, "-m", "demucs", "-n", model, "-d", _device(), "--float32", "-o", str(tmp), str(audio)]
    try:
        subprocess.run(cmd, check=True, stdout=sys.stderr)
    except subprocess.CalledProcessError:
        if _device() == "cpu":
            raise
        cmd[cmd.index("-d") + 1] = "cpu"          # some ops are flaky on MPS: retry on CPU
        subprocess.run(cmd, check=True, stdout=sys.stderr)
    src = tmp / model / audio.stem
    for s, p in stems.items():
        (src / f"{s}.wav").replace(p)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)
    return stems


def ensemble_stems(audio: Path, base: Dict[str, Path], cache_dir: Path, model: Optional[str] = None) -> Dict[str, Path]:
    """Mean of `base` (htdemucs_ft) and a second model's stems, FLAC per stem, cached by
    audio hash + model. Falls back through MODELS if the preferred weights cannot be fetched."""
    import soundfile as sf
    audio = Path(audio)
    root = Path(cache_dir) / "ensemble" / _hash(audio)
    last = None
    for m in ([model] if model else list(MODELS)):
        avg = root / f"avg_{m}"
        got = {s: avg / f"{s}.flac" for s in STEMS}
        if all(p.is_file() for p in got.values()):
            return got
        try:
            second = run_model(audio, m, root / m)
        except Exception as e:                    # noqa: BLE001 - weights missing / download failed
            last = e
            continue
        avg.mkdir(parents=True, exist_ok=True)
        for s in STEMS:
            a, b = _read(Path(base[s])), _read(second[s])
            n = min(a.shape[1], b.shape[1])
            sf.write(str(got[s]), ((a[:, :n] + b[:, :n]) / 2).T, SR, subtype="PCM_24")
        return got
    raise RuntimeError(f"no second separation model usable: {last}")


def bleed_db(vocal: Path, word_spans: List[Tuple[float, float]], pad: float = 0.4, min_gap: float = 1.0) -> dict:
    """Vocal-stem RMS (dBFS) inside gaps with no Whisper word (words dilated by `pad` s, gaps
    >= `min_gap` s), and the same relative to the median sung level. Lower gap level = less bleed."""
    y = _read(Path(vocal)).mean(0)
    hop = int(0.05 * SR)
    m = len(y) // hop
    rms = np.sqrt(np.mean(y[: m * hop].reshape(m, hop) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms)
    t = np.arange(m) * 0.05
    sung = np.zeros(m, bool)
    for a, b in word_spans:
        sung[(t >= a - pad) & (t <= b + pad)] = True
    gap = ~sung
    # keep only gaps long enough to be a real silence of the singer
    keep = np.zeros(m, bool)
    i = 0
    while i < m:
        if gap[i]:
            j = i
            while j < m and gap[j]:
                j += 1
            if (j - i) * 0.05 >= min_gap:
                keep[i:j] = True
            i = j
        else:
            i += 1
    if not keep.any() or not sung.any():
        return {"error": "no usable gap / no sung frames"}
    g = float(20 * np.log10(np.mean(rms[keep] ** 2) ** 0.5))
    s = float(np.median(db[sung]))
    return {"gap_rms_dbfs": round(g, 2), "gap_s": round(float(keep.sum()) * 0.05, 1),
            "sung_median_dbfs": round(s, 2), "gap_vs_sung_db": round(g - s, 2)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("audio")
    ap.add_argument("base_dir", help="dir with the htdemucs_ft {drums,bass,other,vocals}.flac")
    ap.add_argument("--cache", required=True)
    ap.add_argument("--model", default=None)
    ap.add_argument("--lang", default=None)
    a = ap.parse_args()
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import lyrics
        base = {s: Path(a.base_dir) / f"{s}.flac" for s in STEMS}
        doc = lyrics.transcribe(base["vocals"], lang=a.lang, cache_dir=Path(a.cache) / "lyrics")
        words = [(float(w["t"]), float(w["end"])) for w in doc.get("words") or []] or \
                [(float(l["t"]), float(l["end"])) for l in doc["lines"]]
        got = ensemble_stems(Path(a.audio), base, Path(a.cache), a.model)
        out = {"words": len(words), "base_ft": bleed_db(base["vocals"], words),
               "ensemble": bleed_db(got["vocals"], words), "stems": {k: str(v) for k, v in got.items()}}
        print(json.dumps(out, indent=1))
        return 0
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
