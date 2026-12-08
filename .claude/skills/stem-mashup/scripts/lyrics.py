"""Lyric timings for a vocal stem, through the repo's own Whisper pipeline.

Backend comes from app.music_brain.analysis.lyrics_asr.pick_backend: mlx on Apple
Silicon, faster-whisper on CUDA, faster-whisper on CPU otherwise. Model is the
repo default (large-v3-turbo) unless --model / $LYRICS_ASR_MODEL says otherwise.

The repo pipeline auto-detects the language from one 30 s span. On non-English
vocals (Punjabi, Hindi...) over a dense mix it often guesses `en` and every line
is then dropped as low-confidence. `lang` forces the decode language instead.

    python .claude/skills/stem-mashup/scripts/lyrics.py VOCALS.flac --lang pa
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.music_brain.analysis import lyrics_asr as asr  # noqa: E402


class _ForcedLanguage:
    """Wraps a repo ASR engine so language() returns the caller's language."""

    def __init__(self, engine, lang: str):
        self._e, self._lang = engine, lang

    def language(self, audio):
        return self._lang, 1.0

    def run(self, audio, clips, language):
        return self._e.run(audio, clips, self._lang)


def transcribe(vocal: Path, lang: Optional[str] = None, model: Optional[str] = None,
               cache_dir: Optional[Path] = None) -> dict:
    """-> repo doc {lines:[{t,end,text,conf,words}], language, backend, model, stats}.
    Cached as JSON in cache_dir keyed by stem hash + model + lang."""
    vocal = Path(vocal)
    if not vocal.is_file():
        raise FileNotFoundError(f"no vocal stem: {vocal}")
    name = asr.model_name(model)
    cache = None
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache = cache_dir / f"lyrics-{asr.stem_hash(vocal)}-{name}-{lang or 'auto'}.json"
        if cache.is_file():
            try:
                return json.loads(cache.read_text())
            except json.JSONDecodeError:
                pass                                  # truncated by a killed run: treat as a miss
    backend = asr.pick_backend()
    if backend is None:
        raise RuntimeError("no Whisper backend: pip install -r requirements-asr.txt")
    engine = None
    if lang:
        engine = _ForcedLanguage(asr._engine(backend, name), lang)
    doc = asr.transcribe_full(str(vocal), engine=engine, backend=backend, model=name)
    doc["backend"], doc["forced_language"] = backend, lang
    if cache is not None:
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1))
        tmp.replace(cache)                            # atomic: never a half-written cache
    return doc


def _merge(spans, gap):
    out = []
    for t, e in sorted(spans):
        if out and t <= out[-1][1] + gap:
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([t, e])
    return out


def vocal_activity(vocal: Path, drop_db: float = 16.0, min_s: float = 0.6, gap_s: float = 0.25):
    """Sustained singing in a vocal stem, independent of Whisper: 50 ms RMS envelope, active
    where it is within drop_db of the stem's own 95th-percentile level for >= min_s (gaps
    shorter than gap_s bridged). -> [[t, end], ...] song seconds. Whisper drops whole
    stretches of sung lines (Kale Rang: nothing 24.9-52.5 s); this does not."""
    import librosa
    import numpy as np
    y, sr = librosa.load(str(vocal), sr=22050, mono=True)
    hop = int(0.05 * sr)
    rms = librosa.feature.rms(y=y, frame_length=2 * hop, hop_length=hop)[0]
    db = 20 * np.log10(rms + 1e-9)
    on = db > max(float(np.percentile(db, 95)) - drop_db, -70.0)
    spans = []
    i = 0
    while i < len(on):
        if on[i]:
            j = i
            while j < len(on) and on[j]:
                j += 1
            spans.append((i * hop / sr, j * hop / sr))   # real hop, no drift over a long song
            i = j
        else:
            i += 1
    return [s for s in _merge(spans, gap_s) if s[1] - s[0] >= min_s]


def sung_spans(doc: dict, activity, word_gap: float = 0.3, join_gap: float = 0.2):
    """Where someone is singing = Whisper WORD timings (grouped when < word_gap apart; far
    tighter than the 6-9 s line spans) union sustained vocal-stem activity. Falls back to
    line spans only when the doc has no words. -> [{t, end}, ...]"""
    words = [(float(w["t"]), float(w["end"])) for w in doc.get("words") or [] if "t" in w and "end" in w]
    if not words:
        words = [(float(l["t"]), float(l["end"])) for l in doc.get("lines") or []]
    spans = _merge(words, word_gap) + [list(a) for a in activity]
    return [{"t": a, "end": b} for a, b in _merge([tuple(s) for s in spans], join_gap)]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("vocal")
    p.add_argument("--lang", default=None, help="ISO code to force (pa, hi, en...); default auto")
    p.add_argument("--model", default=None)
    a = p.parse_args()
    try:
        doc = transcribe(Path(a.vocal), a.lang, a.model)
    except Exception as e:  # CLI contract: JSON error, non-zero exit
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1
    print(json.dumps({k: doc[k] for k in ("language", "backend", "model", "stats")}
                     | {"lines": [{"t": round(l["t"], 2), "end": round(l["end"], 2), "text": l["text"]}
                                  for l in doc["lines"]]}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
