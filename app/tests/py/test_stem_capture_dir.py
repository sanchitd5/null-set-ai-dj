"""stem_capture finds 4 stems where agent_bridge.separate caches them (songs/<id16>/stems/<model>/),
and still reads the old flat stems/<sha256>_<model>/ layout; seed_cache copies into the flat layout."""
from __future__ import annotations

import numpy as np
import soundfile as sf

from app.sim.stem_capture import STEM_NAMES, _sha256, _stem_dir, seed_cache


def _stems(d):
    d.mkdir(parents=True)
    for n in STEM_NAMES:
        (d / f"{n}.flac").write_bytes(b"x")


def test_stem_dir_prefers_song_folder_then_flat(tmp_path):
    digest = "ab" * 32
    assert _stem_dir(tmp_path, digest) is None
    flat = tmp_path / "stems" / f"{digest}_htdemucs_ft"
    _stems(flat)
    assert _stem_dir(tmp_path, digest) == flat
    new = tmp_path / "songs" / digest[:16] / "stems" / "htdemucs_ft"
    _stems(new)
    assert _stem_dir(tmp_path, digest) == new


def test_stem_dir_ignores_incomplete_set(tmp_path):
    digest = "cd" * 32
    d = tmp_path / "songs" / digest[:16] / "stems" / "htdemucs_ft"
    _stems(d)
    (d / "bass.flac").unlink()
    assert _stem_dir(tmp_path, digest) is None


def test_seed_cache_from_song_folder_writes_flat_layout(tmp_path):
    song = tmp_path / "s.wav"
    sf.write(song, np.zeros((100, 2), np.float32), 22050)
    digest = _sha256(song)
    _stems(tmp_path / "src" / "songs" / digest[:16] / "stems" / "htdemucs_ft")
    out = seed_cache(tmp_path / "dst", tmp_path / "src", [song])
    assert digest[:16] in out
    flat = tmp_path / "dst" / "stems" / f"{digest}_htdemucs_ft"
    assert (flat / "drums.flac").exists() and (flat / "manifest.json").exists()
