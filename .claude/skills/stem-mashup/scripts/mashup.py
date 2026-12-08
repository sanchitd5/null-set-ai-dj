"""Stem-merged mashup builder: YouTube URLs or local files -> one continuous mix.

    .venv/bin/python .claude/skills/stem-mashup/scripts/mashup.py SPEC.json --out OUT.mp3

SPEC.json:
    {"lang": "pa",                      # Whisper decode language (null = auto)
     "blend_bars": 8,                   # stem blend length (tempo-locked pairs)
     "bridge_bars": 4,                  # drumless bridge length (wide tempo gaps)
     "bridge_style": "auto",            # auto | bridge | cut (wide gaps; auto renders both, best QA wins)
     "tracks": [
        {"src": "https://music.youtube.com/watch?v=...", "out": 64},
        {"src": "...", "out": 42},
        {"src": "/abs/path/song.mp3", "in": 102}]}

`in` / `out` are targets in song seconds: `out` = where the track hands over,
`in` = where the incoming track lands (its swap downbeat). Both are snapped to a
4-bar line on the song's own grid, scored against the Whisper lyric lines so a
handover never cuts a sung line. Omitted -> chosen from the analysis.

Pipeline (all repo code): downloader -> agent_bridge.analyze -> agent_bridge.separate
(4 stems, Demucs) -> lyrics.py (repo Whisper, mlx/cuda/cpu auto) -> plan -> render
from stems -> peak-safe master -> report JSON (+ qa.py on the result).

Transition modes (KNOWLEDGE.md has the why):
  blend  - tempo gap <= MAX_VARISPEED: B varispeeds onto A's grid, stem-by-stem
           handover over blend_bars; bass swaps on the swap downbeat; one lead
           vocal at a time; B ramps back to native tempo beat-by-beat after.
  bridge - wider gap: no stretching. A's drums and bass strip out over blend_bars/2,
           a drumless bridge of bridge_bars carries melody + vocal across (one melody
           bed at a time), B's drums and bass land together on B's phrase downbeat.
  cut    - wide gap, bridge_style "cut": all of A out / all of B in on one pair of
           phrase downbeats (4 ms edges), A's last sung span finished.
No echo-out, no spinback, no filter wash.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[4]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

SR = 44100
STEMS = ("drums", "bass", "other", "vocals")
MAX_VARISPEED = 0.08     # >8% tempo gap -> bridge mode (repo keylock cap; melodic stems are rubberband key-locked, see KEYLOCK_STEMS)
KEYLOCK_STEMS = frozenset(os.environ.get("STEM_MASHUP_KEYLOCK", "vocals,other,bass").split(",")) - {""}  # rubberband R3, rest varispeed
RAMP_BEATS = 32        # beat-stepped ramp back to native tempo after a blend (32 micro-steps)
SWAP_RAMP = 0.012        # s, bass/drum swap edge: click-free, still reads as a downbeat cut
VOCAL_FADE_BEATS = 0.5
LINE_GUARD = 0.20        # s, a span counts as crossing t only if it is sung this far either side
ODD_LINE_PEN = 1.5       # planner penalty (~3 s of distance) on a 4-bar line that is not an 8-bar phrase line
GRID_MAX_RESID = 0.06    # s, largest downbeat-vs-beat-grid correction applied
CUT_FADE = 0.004         # s, clean-cut edge (2-5 ms: click-free, still a hard downbeat)


# ----------------------------------------------------------------- inputs

@dataclass
class Track:
    src: str
    path: Path = None
    a: dict = None                      # agent_bridge.analyze payload
    stems: Dict[str, Path] = None
    lines: List[dict] = field(default_factory=list)
    spans: List[dict] = field(default_factory=list)   # sung spans: Whisper words + vocal-stem activity
    t_in: Optional[float] = None
    t_out: Optional[float] = None

    @property
    def bpm(self) -> float:
        return float(self.a["bpm"])

    @property
    def beat(self) -> float:
        return 60.0 / self.bpm

    @property
    def bar(self) -> float:
        return 4 * self.beat

    @property
    def name(self) -> str:
        return self.path.stem


def fetch(src: str, songs_dir: Path) -> Path:
    """Local path as-is; URL -> best native audio stream (opus/aac), decoded once to FLAC in
    its own empty directory. No mp3 re-encode: a second lossy generation only loses detail."""
    p = Path(src).expanduser()
    if p.is_file():
        return p.resolve()
    if not re.match(r"^https?://", src):
        raise ValueError(f"not a file or URL: {src}")
    vid = re.search(r"[?&]v=([\w-]{6,})", src)
    import hashlib
    d = songs_dir / (vid.group(1) if vid else "url_" + hashlib.sha256(src.encode()).hexdigest()[:16])
    d.mkdir(parents=True, exist_ok=True)
    have = sorted(d.glob("*.flac")) or sorted(d.glob("*.mp3"))  # mp3 = earlier downloads, reused
    if not have:
        r = subprocess.run(["yt-dlp", "-q", "--no-playlist", "-f", "bestaudio", "-x", "--audio-format", "flac",
                            "-o", str(d / "%(title)s.%(ext)s"), "--", src],
                           capture_output=True, text=True, timeout=900)
        if r.returncode:
            raise RuntimeError(f"yt-dlp failed for {src}: {r.stderr.strip()[-400:]}")
        have = sorted(d.glob("*.flac"))
    if not have:
        raise RuntimeError(f"download produced no audio: {src}")
    return have[0].resolve()


def prepare(t: Track, songs_dir: Path, lang: Optional[str], cache: Path, log) -> None:
    from app.music_brain.agent_bridge import analyze, separate
    import lyrics
    t.path = fetch(t.src, songs_dir)
    log(f"analyse  {t.name}")
    t.a = analyze(str(t.path))
    log(f"separate {t.name} ({t.bpm:.1f} BPM, {t.a['key']['camelot']})")
    sep = separate(str(t.path), stems=4)
    t.stems = {k: Path(v) for k, v in sep["stems"].items()}
    missing = [s for s in STEMS if s not in t.stems]
    if missing:
        raise RuntimeError(f"{t.name}: stems missing {missing}")
    log(f"lyrics   {t.name}")
    doc = lyrics.transcribe(t.stems["vocals"], lang=lang, cache_dir=cache / "lyrics")
    t.lines = [{"t": float(l["t"]), "end": float(l["end"]), "text": l["text"]} for l in doc["lines"]]
    # Whisper drops sung stretches and its line spans run 6-9 s: cut checks use word timings
    # plus the vocal stem's own activity instead
    t.spans = lyrics.sung_spans(doc, lyrics.vocal_activity(t.stems["vocals"]))


# ----------------------------------------------------------------- planning

def grid4(t: Track) -> np.ndarray:
    """4-bar lines on the song's phrase grid (every 4th downbeat, phase-locked to the 8-bar grid)."""
    db = np.asarray(t.a.get("downbeat_times") or [], float)
    ph = np.asarray(t.a.get("phrase_boundaries_8bar") or [], float)
    if len(db) < 8 or not len(ph):
        return ph
    i = int(np.argmin(np.abs(db - ph[0])))
    return db[i % 4::4]


def crosses(lines: List[dict], t: float) -> Optional[dict]:
    for l in lines:
        if l["t"] + LINE_GUARD < t < l["end"] - LINE_GUARD:
            return l
    return None


def energy_at(t: Track, x: float) -> float:
    et, ec = t.a.get("energy_times") or [], t.a.get("energy_curve") or []
    return float(np.interp(x, et, ec)) if len(et) else 0.0


def odd_line(t: Track, c: float) -> bool:
    """True for a 4-bar line that is not also an 8-bar phrase boundary (CLAUDE.md s4.1 prefers 8)."""
    ph = np.asarray(t.a.get("phrase_boundaries_8bar") or [], float)
    return bool(len(ph)) and float(np.min(np.abs(ph - c))) > 2 * t.beat


def refine_downbeat(t: Track, c: float) -> Tuple[float, float]:
    """Snap a swap downbeat onto the local beat grid: median offset of the detected beats
    within +-2 beats of c, taken modulo one beat. -> (refined, residual s). Residuals beyond
    GRID_MAX_RESID mean the grid is unsteady there: left alone, the residual still reported."""
    bt = np.asarray(t.a.get("beat_times") or [], float)
    near = bt[np.abs(bt - c) <= 2 * t.beat]
    if len(near) < 3:
        return c, 0.0
    res = float(np.median((near - c + t.beat / 2) % t.beat - t.beat / 2))
    return (c + res if abs(res) <= GRID_MAX_RESID else c), res


USER_TOL = 3.0   # owner: a switch may sit at most ~3 s from the time the user asked for
SNAP = "phrase"  # spec "snap": "downbeat" (dance) = nearest downbeat to the user's time
# spec "variant" presets (explicit spec keys win):
#   mashup: true stem mashup, per-pair move choice, vocal-over-beat first where gates pass
#   dance:  choreography-safe, songs as recorded, nearest-downbeat switches, 2-bar blend or cut
VARIANTS = {
    "mashup": {"moves": "auto", "snap": "phrase", "blend_bars": 8, "bridge_bars": 4,
               "bridge_style": "auto"},
    "dance": {"moves": "legacy", "snap": "downbeat", "blend_bars": 2, "bridge_style": "cut"},
}


def _user_cands(t: Track, target: float, lo_floor: float = -1.0) -> np.ndarray:
    """Phrase lines within USER_TOL of a user time; if none, any downbeat in there (still on
    the bar), else the exact time. Never further than USER_TOL from what the user asked."""
    lo, hi = max(target - USER_TOL, lo_floor), target + USER_TOL
    if SNAP == "downbeat":   # dance: the single nearest downbeat, choreography counts stay exact
        db = np.asarray(t.a.get("downbeat_times") or [], float)
        db = db[(db >= lo) & (db <= hi)]
        return db[[int(np.argmin(np.abs(db - target)))]] if len(db) else np.array([max(target, lo_floor)])
    g = grid4(t)
    g = g[(g >= lo) & (g <= hi)] if len(g) else g
    if len(g):
        return g
    db = np.asarray(t.a.get("downbeat_times") or [], float)
    db = db[(db >= lo) & (db <= hi)]
    return db if len(db) else np.array([max(target, lo_floor)])


def pick_exit(A: Track, target: float, check_at: float = 0.0, floor: float = -1.0,
              user: bool = False) -> Tuple[float, dict]:
    """A's handover line: near target, never inside a sung span (checked check_at s later),
    8-bar lines preferred, only lines after `floor`. user=True: within USER_TOL of target."""
    g = grid4(A)
    if user:
        g = _user_cands(A, target, floor)
    else:
        g = g[(g > target - 12) & (g < target + 12) & (g > floor)] if len(g) else np.array([target])
    best, why = None, None
    for c in (g if len(g) else [max(target, floor)]):
        pen = abs(c - target) * 0.5
        hit = crosses(A.spans, c + check_at)
        pen += 8.0 if hit else 0.0
        odd = odd_line(A, c)
        pen += ODD_LINE_PEN if odd else 0.0
        if best is None or pen < best[0]:
            best, why = (pen, float(c)), {"target": target, "crosses_line": bool(hit), "bars_8": not odd,
                                          "penalty": round(pen, 2)}
    return best[1], why


def pick_entry(B: Track, target: Optional[float], bridge: bool, shift: float = 0.0,
               latest: Optional[float] = None) -> Tuple[float, dict]:
    """B's swap downbeat: near target (default: first line after 8 s), a sung span starting
    on it scores up, a span already running across it scores down; 8-bar lines preferred;
    bridge mode also wants an energy rise there (drums + bass land on it)."""
    g = grid4(B)
    user_given = target is not None
    if target is None:
        target = float(g[g >= 8.0][0]) if len(g) and (g >= 8.0).any() else 8.0
        lo, hi = target - 4, target + 40
    else:
        lo, hi = target - 12, target + 12
    target += shift                      # retry offset (+-4 bars): the window moves with it
    lo, hi = lo + shift, hi + shift
    cands = g[(g > max(lo, B.bar * 2)) & (g < hi)] if len(g) else np.array([target])
    if user_given and not shift:
        cands = _user_cands(B, target)
    if latest is not None and (cands <= latest).any():
        cands = cands[cands <= latest]   # B's own handover (out) must still fit after its blend + ramp
    best, why = None, None
    for c in (cands if len(cands) else [target]):
        pen = abs(c - target) * 0.5
        run = crosses(B.spans, c)
        if run:   # B's vocal waits for the span end: the longer the vocal-less hole, the worse
            pen += min(8.0, 2.0 + 0.4 * (run["end"] - c))
        if any(c - 0.1 <= l["t"] <= c + 2 * B.beat for l in B.spans):
            pen -= 3.0
        odd = odd_line(B, c)
        pen += ODD_LINE_PEN if odd else 0.0
        if bridge:
            pen -= 6.0 * max(0.0, energy_at(B, c + B.bar) - energy_at(B, c - B.bar))
        if best is None or pen < best[0]:
            best, why = (pen, float(c)), {"target": target, "bars_8": not odd, "penalty": round(pen, 2)}
    return best[1], why


@dataclass
class Clip:
    """One track's playback: output-time <-> song-time keyframes + per-stem gain keyframes."""
    track: Track
    o: List[float] = field(default_factory=list)          # output seconds
    s: List[float] = field(default_factory=list)          # song seconds (piecewise-linear map)
    gains: Dict[str, List[Tuple[float, float]]] = field(default_factory=lambda: {k: [] for k in STEMS})
    drums_hp: List[Tuple[float, float]] = field(default_factory=list)   # HPF'd drum layer (B pre-swap)
    spin: Optional[dict] = None          # backspin: {"o", "s", "len", "rate0", "vocals"} (A's last stretch reversed)

    def key(self, o: float, s: float) -> None:
        if self.o and o <= self.o[-1] + 1e-6:
            if abs(s - self.s[-1]) > 1e-3:
                raise ValueError(f"{self.track.name}: non-monotonic map at {o:.2f}s")
            return
        self.o.append(o)
        self.s.append(s)

    def song_to_out(self, s: float) -> float:
        """Extend native tempo past the last keyframe."""
        if s >= self.s[-1]:
            return self.o[-1] + (s - self.s[-1])
        return float(np.interp(s, self.s, self.o))

    def out_to_song(self, o: float) -> float:
        if o >= self.o[-1]:
            return self.s[-1] + (o - self.o[-1])
        return float(np.interp(o, self.o, self.s))


def g_set(c: Clip, stem: str, pts: List[Tuple[float, float]]) -> None:
    c.gains[stem].extend(pts)


KEY_SAFE_MIN = 0.6   # CLAUDE.md s4.3 / autopilot.js KEY_SAFE_MIN: melodies may overlap at or above this


def key_score(A: Track, B: Track) -> float:
    """Repo Camelot table (matching/techniques.camelot_score) plus the live console's
    diagonal move (+-1 hour, letter flipped) = 0.75 per CLAUDE.md s4.3 / dj-mind.js."""
    from app.music_brain.matching.techniques import camelot_score
    a, b = str(A.a["key"]["camelot"]), str(B.a["key"]["camelot"])
    s = camelot_score(a, b)
    m = [re.match(r"^(\d{1,2})([AB])$", k.strip(), re.I) for k in (a, b)]
    if s == 0.0 and all(m) and m[0][2].upper() != m[1][2].upper():
        d = min((int(m[0][1]) - int(m[1][1])) % 12, (int(m[1][1]) - int(m[0][1])) % 12)
        s = 0.75 if d == 1 else s
    return s


BLEND_KINDS = ("blend", "overlay", "overlay_b")   # tempo-locked moves: B is key-locked onto A's grid (gap <= MAX_VARISPEED)
SPIN_BEATS = 0.75        # backspin length: A's last 0.75 beat reversed + decelerated
SPIN_RATE0 = 2.0         # reverse read speed at the start of the spin (falls to 0: pitch drops)
OVER_GAIN = 1.3          # guest acapella level over the other track's beat (+2.3 dB)
OVER_MIN_BARS = 4        # an acapella overlay must carry the lead vocal at least this long to count


def legacy_move(gap: float, style: str, bb: int, brb: int) -> dict:
    return {"kind": "blend" if gap <= MAX_VARISPEED else style, "blend_bars": bb, "bridge_bars": brb}


def clean_ends(spans: List[Tuple[float, float]], lo: float, hi: float, fade: float) -> List[float]:
    """Output-time ends of sung spans inside [lo, hi] that a vocal fade can follow without touching the
    next span (no span starts within fade + 50 ms after the end): the places a lead vocal may leave."""
    return [e for (s0, e) in spans if lo <= e <= hi
            and not any(e - 0.01 < n0 < e + fade + 0.05 for (n0, _) in spans)]


def plan(tracks: List[Track], blend_bars: int, bridge_bars: int, style: str = "bridge",
         a_shift: int = 0, b_shift: int = 0, nudge: Optional[Dict[int, float]] = None,
         moves: Optional[List[dict]] = None, tail_s: Optional[float] = None) -> Tuple[List[Clip], List[dict]]:
    """moves[k] = {"kind": blend | overlay | bridge | cut | backspin, blend_bars, bridge_bars,
    over_bars, b_target} for transition k (None -> legacy: blend for gap <= 8 %, else `style`).
    a_shift / b_shift: retry offsets in bars of the swap targets. tail_s: stop the last track
    that many song-seconds after its swap (audition snippets)."""
    clips = [Clip(t) for t in tracks]
    first = tracks[0]
    start = float(first.t_in or 0.0)
    clips[0].key(0.0, start)
    for s in STEMS:
        g_set(clips[0], s, [(0.0, 1.0)])
    notes = []
    for k in range(len(tracks) - 1):
        A, B, ca, cb = tracks[k], tracks[k + 1], clips[k], clips[k + 1]
        gap = abs(B.bpm / A.bpm - 1)
        mv = (moves[k] if moves and k < len(moves) else None) or legacy_move(gap, style, blend_bars, bridge_bars)
        kind = mv["kind"]
        bb, brb, over = int(mv.get("blend_bars", blend_bars)), int(mv.get("bridge_bars", bridge_bars)), int(mv.get("over_bars", 0))
        if kind in BLEND_KINDS and gap > MAX_VARISPEED:
            raise ValueError(f"{kind} needs a tempo gap <= {MAX_VARISPEED:.0%}, got {gap:.1%}")
        mode = "blend" if kind in BLEND_KINDS else "bridge"
        cut, spin, fill = kind in ("cut", "cut_fill"), kind == "backspin", kind == "cut_fill"
        P = (bb / 2) * A.bar
        a_target = (A.t_out if A.t_out is not None else ca.s[-1] + 60.0) + a_shift * A.bar
        key_s = key_score(A, B)
        clash = key_s < KEY_SAFE_MIN                  # melodies never overlap on a key clash
        floor = ca.s[-1] + A.bar         # the handover line must lie ahead of what A already played
        u = A.t_out is not None and not a_shift      # user time: switch stays within USER_TOL
        if kind == "overlay":
            # A's vocal rides on past the swap on purpose: a line across the swap is the move
            a_swap, a_why = pick_exit(A, a_target, floor=floor, user=u)
        elif kind == "blend":
            # A's vocal rides Q/2 past the swap: a line starting in there is a cut too
            a_swap, a_why = pick_exit(A, a_target, check_at=(bb / 4) * A.bar, floor=floor, user=u)
        elif cut:
            # A's last line must be finished at the cut (fill: and the bar before it)
            a_swap, a_why = pick_exit(A, a_target, floor=floor, user=u)
        elif spin:
            # the spin starts SPIN_BEATS before the swap: no sung word may be open there
            a_swap, a_why = pick_exit(A, a_target, check_at=-SPIN_BEATS * A.beat, floor=floor, user=u)
        else:
            # drums gone at a_swap; A's vocal must not be mid-line when B lands D later
            # the switch the ear hears is B landing D later: aim that at the user's time
            a_swap, a_why = pick_exit(A, a_target - brb * B.bar, check_at=brb * B.bar,
                                      floor=floor, user=u)
        latest = None
        if B.t_out is not None and k + 1 < len(tracks) - 1:   # B is a middle track with its own out
            latest = B.t_out - (max(4 if kind == "overlay_b" else bb / 2, over) * B.bar + RAMP_BEATS * B.beat + 2 * B.bar if mode == "blend"
                                else 4 * B.bar)
        b_in = mv.get("b_target", B.t_in)
        b_swap, b_why = pick_entry(B, b_in, bridge=(kind == "bridge"), shift=b_shift * B.bar, latest=latest)
        a_swap, a_res = refine_downbeat(A, a_swap)
        a_swap = max(a_swap, floor)              # refinement must not pull A behind what it played
        b_swap, b_res = refine_downbeat(B, b_swap)
        # kick alignment from QA's measured phase (B song seconds; + = B's kick later)
        b_swap += (nudge or {}).get(k, 0.0)
        if kind == "overlay" and B.t_out is not None and k + 1 < len(tracks) - 1:
            # B must still play on to its own out after the lock + ramp: caps how long A's vocal can ride
            over = max(min(over, int((B.t_out - b_swap - RAMP_BEATS * B.beat) / A.bar)), 0)
        a_prev_end = ca.s[-1]
        spin_len = SPIN_BEATS * A.beat
        if cut or spin:
            P = 0.0
        elif a_swap - P < a_prev_end:
            P = max(A.bar, a_swap - a_prev_end)
        o1 = ca.song_to_out(a_swap - P - (spin_len if spin else 0.0))
        ca.key(o1, a_swap - P - (spin_len if spin else 0.0))
        bridge_note = {}
        if cut:
            o_s = o2 = o1
            beat_o = B.beat
            ca.key(o_s, a_swap)
            o_f = o_s - (B.bar if fill else 0.0)     # fill: B's own bar of drums leading into its downbeat
            if fill:
                cb.key(o_f, b_swap - B.bar)
            cb.key(o_s - CUT_FADE, b_swap - CUT_FADE)
            cb.key(o_s, b_swap)
            for s in STEMS:   # one downbeat: all of A out, all of B in, 4 ms edges
                early = fill and s in ("drums", "bass")   # fill: A's kick + sub leave a bar early, B's drums take over
                if early:
                    g_set(ca, s, [(o_f - CUT_FADE, 1.0), (o_f, 0.0)])
                else:
                    g_set(ca, s, [(o_s - CUT_FADE, 1.0), (o_s, 0.0)])
                if fill and s == "drums":
                    g_set(cb, s, [(o_f - CUT_FADE, 0.0), (o_f, 1.0)])
                else:
                    g_set(cb, s, [(o_s - CUT_FADE, 0.0), (o_s, 1.0)])
            v_win_end = o_s
        elif spin:
            # A plays on to a_swap - spin_len, then its last stretch runs backwards, slowing to a stop
            # (render: Clip.spin); B lands on its downbeat at a_swap's output time. Gains stay 1 so the
            # spin continues the forward audio without a notch; a vocal only when no span is in the source.
            o_c = o1
            o_s = o2 = o_c + spin_len
            beat_o = B.beat
            sp_lo = a_swap - spin_len - SPIN_RATE0 * spin_len / 2
            ca.spin = {"o": o_c, "s": a_swap - spin_len, "len": spin_len, "rate0": SPIN_RATE0,
                       "vocals": not any(s0 < a_swap - spin_len and e > sp_lo for s0, e in
                                         ((l["t"], l["end"]) for l in A.spans))}
            if not ca.spin["vocals"]:
                g_set(ca, "vocals", [(o_c - CUT_FADE, 1.0), (o_c, 0.0)])
            cb.key(o_s - CUT_FADE, b_swap - CUT_FADE)
            cb.key(o_s, b_swap)
            for s in STEMS:
                g_set(cb, s, [(o_s - CUT_FADE, 0.0), (o_s, 1.0)])
            v_win_end = o_s
            bridge_note = {"spin_s": [round(o_c, 2), round(o_s, 2)], "spin_vocals": ca.spin["vocals"]}
        elif mode == "blend":
            Qg = (4 if kind == "overlay_b" else bb / 2) * A.bar   # stem hand-over window after the swap
            Q = max(Qg, over * A.bar)               # B stays locked to A's grid this long (overlay)
            r = A.bpm / B.bpm                       # B song-seconds per output second
            o_s, o2 = o1 + P, o1 + P + Q
            ca.key(o2, a_swap + Q)
            cb.key(o1, b_swap - P * r)
            cb.key(o_s, b_swap)
            cb.key(o2, b_swap + Q * r)
            # beat-stepped ramp back to B's native tempo
            o_c, s_c, steps = o2, b_swap + Q * r, RAMP_BEATS if abs(r - 1) > 0.002 else 0
            for i in range(1, steps + 1):
                rate = r + (1 - r) * i / steps
                s_c += B.beat
                o_c += B.beat / rate
                cb.key(o_c, s_c)
            beat_o = A.beat
            # A: bass + kick out on the swap (one kick, one sub); A's hats/snare ride 1 bar
            # high-passed so the groove hands over without two kicks
            g_set(ca, "bass", [(o_s - SWAP_RAMP, 1.0), (o_s, 0.0)])
            g_set(ca, "drums", [(o_s - SWAP_RAMP, 1.0), (o_s, 0.0)])
            ca.drums_hp = ca.drums_hp + [(o_s - SWAP_RAMP, 0.0), (o_s, 1.0), (o_s + A.bar, 0.0)]
            # B: HPF'd drums under A, melody up into the swap, bass + full drums on it
            cb.drums_hp = [(o1, 0.0), (o_s - SWAP_RAMP, 0.8), (o_s, 0.0)]
            g_set(cb, "drums", [(o_s - SWAP_RAMP, 0.0), (o_s, 1.0)])
            g_set(cb, "bass", [(o_s - SWAP_RAMP, 0.0), (o_s, 1.0)])
            if clash:   # A's melody gone by the swap, B's comes in after it
                g_set(ca, "other", [(o_s - P / 2, 1.0), (o_s, 0.0)])
                g_set(cb, "other", [(o1, 0.0), (o_s, 0.0), (o_s + Qg / 2, 1.0)])
            else:
                g_set(ca, "other", [(o_s - P / 2, 1.0), (o_s + Qg / 2, 0.0)])
                g_set(cb, "other", [(o1, 0.0), (o_s - P / 2, 0.0), (o_s, 1.0)])
            ramp_end = o_c
            v_win_end = o_s + (over * A.bar if kind == "overlay" else Qg / 2)
        else:
            D = brb * B.bar
            o_b = o1 + P                              # drums/bass gone, bridge starts
            o_s = o_b + D                             # B drums + bass land
            ca.key(o_s, a_swap + D)
            cb.key(o_b, b_swap - D)
            cb.key(o_s, b_swap)
            beat_o = B.beat
            g_set(ca, "drums", [(o1, 1.0), (o_b, 0.0)])
            g_set(ca, "bass", [(o1 + P / 2, 1.0), (o_b, 0.0)])
            # one melody bed at a time, always (two tempos = two grids): A's out, then B's in
            g_set(ca, "other", [(o_b, 1.0), (o_b + D / 2, 0.0)])
            g_set(cb, "other", [(o_b, 0.0), (o_b + D / 2, 0.0), (o_s, 1.0)])
            g_set(cb, "drums", [(o_s - SWAP_RAMP, 0.0), (o_s, 1.0)])
            g_set(cb, "bass", [(o_s - SWAP_RAMP, 0.0), (o_s, 1.0)])
            o2 = o_s
            v_win_end = o_s
            bridge_note = {"bridge_out_s": round(o_b, 2)}
        # one lead vocal at a time: A finishes its line, B starts on a line start after that
        a_lines = [(ca.song_to_out(l["t"]), ca.song_to_out(l["end"])) for l in A.spans]
        ends = [e for (s0, e) in a_lines if o1 - P <= e <= v_win_end]
        running = [(s0, e) for (s0, e) in a_lines if s0 < v_win_end - LINE_GUARD < e]
        if cut or spin:
            v_out = v_in = o_s                      # the 4 ms cut edges above carry the vocals too
        else:
            fade = VOCAL_FADE_BEATS * beat_o
            if kind == "overlay":
                # A's lead vocal rides over B's instrumental until the last line that ends cleanly
                # inside the hold; a line still running at its end is dropped, never faded mid-word
                ce = clean_ends(a_lines, o_s, v_win_end, fade)
                v_out = (max(ce) + 0.05) if ce else o_s
                running = []
            elif kind == "overlay_b":
                # B's lead vocal rides over A's instrumental from the window start: A's vocal has left
                # by then, on the last line end that is clean (a line open at the window start = forced)
                ce = clean_ends(a_lines, -1e9, o1 + 0.01, fade)
                cross = [1 for (s0, e) in a_lines if s0 < o1 - LINE_GUARD and e > o1 + LINE_GUARD]
                v_out = (max(ce) + 0.05) if ce else o1
                running = [(0, 0)] if cross and not ce else []
            else:
                # a line that only STARTS inside the window is simply not sung: A's vocal leaves at the
                # end of the line before it (never fade a word; the user's switch time stays put)
                late = [s0 for (s0, e) in running if s0 >= o1]
                if late:
                    before = [e for (s0, e) in a_lines if e <= min(late) - LINE_GUARD]
                    v_out = (max(before) + 0.05) if before else o1
                    v_out = min(v_out, min(late) - VOCAL_FADE_BEATS * beat_o - 0.05)
                    running = []
                elif running:
                    v_out = v_win_end                   # forced fade inside a line (scored against above)
                elif ends:
                    v_out = max(ends) + 0.05
                else:
                    v_out = o1
            if kind == "overlay":   # the guest acapella sits over a beat with no vocal of its own: bring it forward
                g_set(ca, "vocals", [(o_s, 1.0), (o_s + 4 * A.beat, OVER_GAIN)])
            g_set(ca, "vocals", [(v_out, OVER_GAIN if kind == "overlay" else 1.0), (v_out + fade, 0.0)])
            # B's vocal opens at the first point after A's fade that is not inside a B span
            b_lines = sorted((cb.song_to_out(l["t"]), cb.song_to_out(l["end"])) for l in B.spans)
            v_in = max(v_out + fade, o1, cb.o[0])   # never before B's audio starts (line clamp)
            for s0, e in b_lines:
                if s0 + LINE_GUARD < v_in < e - LINE_GUARD:
                    v_in = e
            g_set(cb, "vocals", [(v_in - 0.03, 0.0), (v_in, 1.0)])
        notes.append({"from": A.name, "to": B.name, "mode": mode, "kind": kind, "tempo_gap_pct": round(gap * 100, 2),
                      "camelot": f"{A.a['key']['camelot']}->{B.a['key']['camelot']}", "key_score": key_s,
                      "melody_staggered": clash, "forced_vocal_fade": bool(running),
                      "a_swap_song_s": round(a_swap, 2), "b_swap_song_s": round(b_swap, 2),
                      "a_choice": a_why, "b_choice": b_why,
                      "grid_resid_ms": {"a": round(a_res * 1000, 1), "b": round(b_res * 1000, 1)},
                      "style": "blend" if mode == "blend" else kind,
                      "window_out_s": ([round((o_f if fill else o1) - 0.5, 2), round(o_s + 0.5, 2)] if (cut or spin)
                                       else [round(o1, 2), round(o2, 2)]),
                      "swap_out_s": round(o_s, 2),
                      "vocal_out_s": round(v_out, 2), "vocal_in_s": round(v_in, 2)}
                     | ({"over_vocal_bars": round((v_out - o_s) / A.bar, 1), "over_bars_eff": over} if kind == "overlay" else {})
                     | ({"over_vocal_bars": round((o_s - v_in) / A.bar, 1),
                         "vocal_hole_s": round(max(0.0, v_in - v_out - fade), 2)} if kind == "overlay_b" else {})
                     | ({"ramp_end_out_s": round(ramp_end, 2)} if mode == "blend" else {})
                     | bridge_note)
    last, cl = tracks[-1], clips[-1]
    end = last.t_out if (last.t_out is not None and len(tracks) == 1) else float(last.a["duration"]) - 0.05
    if tail_s is not None:
        end = min(end, b_swap + tail_s)
    o_end = cl.song_to_out(end)
    cl.key(o_end, end)
    for s in STEMS:
        g_set(cl, s, [(o_end - 2 * last.bar, 1.0), (o_end, 0.0)])
    return clips, notes


# ----------------------------------------------------------------- rendering

def _load(path: Path, s0: float, s1: float) -> np.ndarray:
    import librosa
    y, _ = librosa.load(str(path), sr=SR, mono=False, offset=max(0.0, s0), duration=max(0.01, s1 - max(0.0, s0)))
    y = np.atleast_2d(y).astype(np.float32)
    if y.shape[0] == 1:
        y = np.vstack([y, y])
    if s0 < 0:
        y = np.concatenate([np.zeros((2, int(-s0 * SR)), np.float32), y], axis=1)
    return y


def _warp(y: np.ndarray, s0: float, o_axis: np.ndarray, c: Clip, stem: Optional[str] = None) -> np.ndarray:
    """Read the song at map(o) for every output sample. Rate-1 spans copy exactly. Varying
    spans: key-locked rubberband R3 (stretch.py) for the stems in KEYLOCK_STEMS, else
    varispeed (4x-oversampled copy, polyphase, linear interp; pitch moves with tempo)."""
    from scipy.signal import resample_poly
    pos = np.interp(o_axis, c.o, c.s) - s0           # song seconds into y
    idx = pos * SR
    if stem in KEYLOCK_STEMS and not np.allclose(np.diff(idx), 1.0, atol=1e-6):
        import stretch
        return stretch.warp_keylock(y, s0, o_axis, c.o, c.s, formant=(stem == "vocals"))
    if np.allclose(np.diff(idx), 1.0, atol=1e-6):
        i0 = int(round(idx[0]))
        out = np.zeros((2, len(idx)), np.float32)
        seg = y[:, max(0, i0): i0 + len(idx)]
        out[:, max(0, -i0): max(0, -i0) + seg.shape[1]] = seg
        return out
    up = resample_poly(y, 4, 1, axis=1).astype(np.float32)
    x = np.clip(idx * 4, 0, up.shape[1] - 1)
    return np.stack([np.interp(x, np.arange(up.shape[1]), up[ch]) for ch in range(2)]).astype(np.float32)


def _env(pts: List[Tuple[float, float]], o_axis: np.ndarray, default: float) -> np.ndarray:
    """Gain automation; equal-power (sin/cos) between keyframes."""
    if not pts:
        return np.full(len(o_axis), default, np.float32)
    pts = sorted(pts)
    t = np.array([p[0] for p in pts])
    v = np.array([p[1] for p in pts])
    lin = np.interp(o_axis, t, v)
    i = np.clip(np.searchsorted(t, o_axis) - 1, 0, len(t) - 2) if len(t) > 1 else np.zeros(len(o_axis), int)
    if len(t) > 1:
        a, b = v[i], v[i + 1]
        span = np.maximum(t[i + 1] - t[i], 1e-9)
        f = np.clip((o_axis - t[i]) / span, 0, 1)
        up = b > a
        shaped = np.where(up, a + (b - a) * np.sin(f * np.pi / 2), b + (a - b) * np.cos(f * np.pi / 2))
        inside = (o_axis >= t[0]) & (o_axis <= t[-1])
        lin = np.where(inside, shaped, lin)
    return lin.astype(np.float32)


def _hpf(y: np.ndarray, hz: float) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt
    return sosfiltfilt(butter(4, hz, "hp", fs=SR, output="sos"), y, axis=1).astype(np.float32)


HOP = 441                # envelope frame = 10 ms
FX_DEFAULT = {"duck": True, "dip": True, "glue": True}
DUCK_DB = 4.0            # dB the instrumental's `other` stem drops in 300 Hz - 4 kHz while a guest vocal sings
DIP_DB = 2.5             # extra dB in 2 - 4 kHz (vocal presence space)
GLUE_WET_DB = -18.0      # guest-vocal plate send level vs dry
GLUE_PREDELAY = 0.020    # s
GLUE_RT60 = 0.7          # s, short plate
GLUE_HPF = 300.0         # Hz, high-passed returns


def _frames(x: np.ndarray, i0: int, F: int) -> np.ndarray:
    """10 ms RMS envelope of a (2, L) part placed at sample i0 -> (F,) on the timeline frame grid."""
    m = x.shape[1] // HOP
    out = np.zeros(F, np.float32)
    if m:
        rms = np.sqrt(np.mean(x[:, : m * HOP].mean(0).reshape(m, HOP) ** 2, axis=1) + 1e-12)
        f0 = i0 // HOP
        out[f0: f0 + m] = rms[: max(0, F - f0)]
    return out


def _smooth(a: np.ndarray, atk: int = 2, rel: int = 20) -> np.ndarray:
    """One-pole attack / release on a frame envelope (a duck that opens fast and lets go slowly)."""
    o, v = np.empty_like(a), 0.0
    for i, x in enumerate(a):
        v += (x - v) / (atk if x > v else rel)
        o[i] = v
    return o


def _up(a: np.ndarray, i0: int, L: int) -> np.ndarray:
    return np.interp((i0 + np.arange(L)) / HOP - 0.5, np.arange(len(a)), a).astype(np.float32)


def _band(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    from scipy.signal import butter, sosfiltfilt
    return sosfiltfilt(butter(2, [lo, hi], "bp", fs=SR, output="sos"), x, axis=1).astype(np.float32)


def _plate_ir(seed: int = 7) -> np.ndarray:
    """Short stereo plate: decorrelated exponentially decaying noise, 20 ms pre-delay, unit energy."""
    rng = np.random.default_rng(seed)
    n = int(GLUE_RT60 * 1.2 * SR)
    t = np.arange(n) / SR
    ir = rng.standard_normal((2, n)) * np.exp(-6.9 * t / GLUE_RT60)
    ir = np.concatenate([np.zeros((2, int(GLUE_PREDELAY * SR))), ir], axis=1)
    return (ir / np.sqrt((ir ** 2).sum(axis=1, keepdims=True))).astype(np.float32)


def _leak(other: np.ndarray, voc: np.ndarray, w: np.ndarray) -> float:
    """dBFS of the instrumental's own vocal still inside `other` (300-4000 Hz): g = <o,v>/<v,v> over the
    samples where the duck is active (w > 0.5); level of g*v."""
    sel = w > 0.5
    if sel.sum() < SR // 2:
        return float("nan")
    o, v = _band(other, 300, 4000).mean(0)[sel], _band(voc, 300, 4000).mean(0)[sel]
    g = float(np.dot(o, v) / (np.dot(v, v) + 1e-12))
    return round(20 * np.log10(abs(g) * float(np.sqrt(np.mean(v ** 2))) + 1e-9), 1)


def render(clips: List[Clip], log, fx: Optional[dict] = None) -> Tuple[np.ndarray, dict]:
    """Sum every clip's stems through its gain automation. fx (default on): while one track's vocal
    is the GUEST (its own beat gone, another track's beat carrying) the beat track's `other` is
    ducked in 300-4k (DUCK_DB) and 2-4k (DIP_DB) by the guest vocal's envelope, and the guest vocal
    gets a small high-passed plate send (GLUE_WET_DB). Stats under ov["fx"]."""
    fx = FX_DEFAULT if fx is None else fx
    total = max(c.o[-1] for c in clips)
    n = int(total * SR) + 1
    F = n // HOP + 2
    mix = np.zeros((2, n), np.float32)
    parts: List[dict] = []                     # per clip: stem -> gained part, + "raw_vocals"
    spans = []
    ref = None
    for c in clips:
        i0, i1 = int(c.o[0] * SR), min(n, int(c.o[-1] * SR))
        o_axis = np.arange(i0, i1) / SR
        s_lo, s_hi = min(c.s) - 0.5, max(c.s) + 0.5
        # level-match: every track plays at the first track's loudness over the part heard
        loud = _lufs(_load(c.track.path, max(0.0, s_lo), s_hi))
        ref = loud if ref is None else ref
        trim = float(np.clip(10 ** ((ref - loud) / 20), 0.5, 2.0))
        log(f"render   {c.track.name} {c.o[0]:.1f}-{c.o[-1]:.1f}s  trim {20 * np.log10(trim):+.1f} dB")
        d: dict = {"trim": trim}
        for stem in STEMS:
            y = _warp(_load(c.track.stems[stem], s_lo, s_hi), s_lo, o_axis, c, stem)
            g = _env(c.gains[stem], o_axis, 1.0) * trim
            d[stem] = y * g
            if stem == "drums" and c.drums_hp:
                d[stem] = d[stem] + _hpf(y, 150.0) * _env(c.drums_hp, o_axis, 0.0) * trim
            if stem == "vocals":
                d["raw_vocals"] = y
        parts.append(d)
        spans.append((i0, i1))
    stats: dict = {}
    if any(fx.values()) and len(clips) > 1:
        # frame-level roles: instrumental carrier (its beat stems are up) vs guest vocal
        t_f = (np.arange(F) + 0.5) * HOP / SR
        instr, voc = [], []
        for c, d, (i0, i1) in zip(clips, parts, spans):
            ig = np.max([_env(c.gains[s_], t_f, 1.0) * (t_f >= c.o[0]) * (t_f <= c.o[-1]) for s_ in ("drums", "bass", "other")], axis=0)
            instr.append(ig)
            e = _frames(d["vocals"], i0, F)
            ref95 = float(np.percentile(e[e > 0], 95)) if (e > 0).any() else 1.0
            voc.append(np.clip((20 * np.log10(e + 1e-9) - (20 * np.log10(ref95) - 30)) / 12, 0, 1))
        guest = []
        for i in range(len(clips)):
            carrier = np.max([instr[j] for j in range(len(clips)) if j != i], axis=0)
            guest.append(voc[i] * (instr[i] < 0.3) * (carrier > 0.5))
        ir = _plate_ir() if fx.get("glue") else None
        for j, (c, d, (i0, i1)) in enumerate(zip(clips, parts, spans)):
            act = _smooth(np.max([guest[i] for i in range(len(clips)) if i != j], axis=0))
            L = d["other"].shape[1]
            if act.max() > 0.05 and (fx.get("duck") or fx.get("dip")):
                a = _up(act, i0, L)
                before = d["other"]
                o = before.copy()
                if fx.get("duck"):
                    o = o - _band(before, 300, 4000) * (1 - 10 ** (-DUCK_DB * a / 20))[None]
                if fx.get("dip"):
                    o = o - _band(before, 2000, 4000) * (1 - 10 ** (-DIP_DB * a / 20))[None]
                st = {"active_s": round(float((a > 0.5).sum()) / SR, 2),
                      "mean_cut_db": round(float(np.mean(a[a > 0.5])) * (DUCK_DB * bool(fx.get("duck")) + DIP_DB * bool(fx.get("dip"))), 1)}
                st["own_vocal_leak_dbfs_before"] = _leak(before, d["raw_vocals"], a)
                st["own_vocal_leak_dbfs_after"] = _leak(o, d["raw_vocals"], a)
                d["other"] = o
                stats[f"duck_{c.track.name}"] = st
            g_f = guest[j]
            if ir is not None and g_f.max() > 0.05:
                from scipy.signal import fftconvolve, butter, sosfilt
                gm = _up(_smooth(g_f, 2, 8), i0, d["vocals"].shape[1])
                dry = d["vocals"] * gm[None]
                wet = np.stack([fftconvolve(dry[ch], ir[ch])[: dry.shape[1] + ir.shape[1] - 1] for ch in range(2)])
                wet = sosfilt(butter(2, GLUE_HPF, "hp", fs=SR, output="sos"), wet, axis=1)
                sel = gm > 0.5
                if sel.any():
                    wet *= 10 ** (GLUE_WET_DB / 20) * float(np.sqrt(np.mean(dry[:, sel] ** 2)) / (np.sqrt(np.mean(wet[:, : dry.shape[1]][:, sel] ** 2)) + 1e-9))
                    m_ = min(wet.shape[1], n - i0)
                    mix[:, i0:i0 + m_] += wet[:, :m_].astype(np.float32)
                    stats[f"glue_{c.track.name}"] = {"wet_db": GLUE_WET_DB, "active_s": round(float(sel.sum()) / SR, 2)}
    buses = {"bass": [], "vocals": []}          # per-track gained stems, for the overlap report
    for c, d, (i0, i1) in zip(clips, parts, spans):
        for stem in STEMS:
            mix[:, i0:i1] += d[stem]
            if stem in buses:
                buses[stem].append((i0, d[stem]))
        if c.spin:
            j0, sp = _spin(c, d["trim"])
            m = min(sp.shape[1], n - j0)
            mix[:, j0:j0 + m] += sp[:, :m]
    return mix, _overlaps(buses, n) | ({"fx": stats} if stats else {})


def _spin(c: Clip, trim: float) -> Tuple[int, np.ndarray]:
    """Backspin audio: the track's stems summed, read BACKWARDS from the spin start at a rate that
    falls linearly from rate0 to 0 over `len` s (pitch drops, then it stops); last 12 % fades out."""
    sp = c.spin
    L, r0 = sp["len"], sp["rate0"]
    tau = np.arange(int(L * SR)) / SR
    pos = sp["s"] - r0 * (tau - tau ** 2 / (2 * L))          # song seconds, moving backwards
    lo = float(pos[-1]) - 0.05
    y = sum(_load(c.track.stems[st], lo, sp["s"] + 0.05) for st in STEMS if st != "vocals" or sp["vocals"])
    x = (pos - lo) * SR
    out = np.stack([np.interp(x, np.arange(y.shape[1]), y[ch]) for ch in range(2)]).astype(np.float32)
    tail = np.clip((L - tau) / (0.12 * L), 0.0, 1.0)
    return int(round(sp["o"] * SR)), out * np.sin(tail * np.pi / 2).astype(np.float32) * trim


def _lufs(y: np.ndarray) -> float:
    """Median 3 s short-term loudness (BS.1770 K-weighted); median ignores breakdowns."""
    import qa
    _, st = qa.short_term_lufs(y)
    return float(np.median(st))


def _overlaps(buses: dict, n: int, hop: int = 2205) -> dict:
    """Seconds where two tracks' bass (sub, <120 Hz) or two tracks' vocals sound together."""
    from scipy.signal import butter, sosfiltfilt
    lp = butter(4, 120, "lp", fs=SR, output="sos")
    out = {}
    for stem, parts in buses.items():
        frames = []
        for i0, p in parts:
            x = sosfiltfilt(lp, p.mean(0)) if stem == "bass" else p.mean(0)
            full = np.zeros(n, np.float32)
            full[i0:i0 + len(x)] = x
            m = len(full) // hop
            rms = np.sqrt(np.mean(full[: m * hop].reshape(m, hop) ** 2, axis=1) + 1e-12)
            frames.append(20 * np.log10(rms) > -40.0)
        both = np.sum(frames, axis=0) >= 2 if len(frames) > 1 else np.zeros(1, bool)
        out[f"{stem}_overlap_s"] = round(float(both.sum()) * hop / SR, 2)
        out[f"{stem}_overlap_at_s"] = [round(i * hop / SR, 1) for i in np.flatnonzero(both)[:50]]
    return out


def master(mix: np.ndarray, out: Path) -> dict:
    """Master (master.py): 25 Hz HPF, ONE static gain to -9.5 LUFS integrated, 4x-oversampled
    lookahead true-peak limiter, 24-bit FLAC + 320k mp3, ceiling -1.0 dBTP verified on the mp3."""
    import master as _master
    peak = float(np.abs(mix).max()) or 1.0
    return {"pre_master_peak": round(20 * np.log10(peak), 2)} | _master.master_mix(mix, out)


# ----------------------------------------------------------------- main

def next_version(base: Path) -> Path:
    """OUT.mp3 -> OUT_v(N+1).mp3 past the highest existing version, so the newest render
    always has the highest number; earlier versions are never overwritten."""
    stem = re.sub(r"_v\d+$", "", base.stem)
    pat = re.compile(rf"^{re.escape(stem)}_v(\d+)\.")
    n = max([int(m[1]) for f in base.parent.glob(f"{stem}_v*") if (m := pat.match(f.name))] or [0])
    return base.with_name(f"{stem}_v{n + 1}{base.suffix}")


def run_qa(audio: Path, plan_json: Path, png: Path) -> dict:
    r = subprocess.run([sys.executable, str(Path(__file__).with_name("qa.py")), str(audio),
                        "--plan", str(plan_json), "--png", str(png)], capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return {"error": f"qa produced no JSON (exit {r.returncode})"}


def qa_fails(qa: dict) -> List[str]:
    if "error" in qa:
        return [qa["error"]]
    out = [c["check"] for c in qa.get("checks", []) if not c.get("pass")]
    for t in qa.get("transitions", []):
        for k in ("loudness_pass", "flux_pass"):
            if not t.get(k, True):
                out.append(f"{t['from']}->{t['to']}: {k[:-5]}")
        for k in ("beat", "clicks"):
            if not t.get(k, {}).get("pass", True):
                out.append(f"{t['from']}->{t['to']}: {k}")
    return out


def qa_score(qa: dict, fails: List[str]) -> Tuple[int, float, float]:
    """Lower is better: fewest failing gates, then the largest loudness bump/dip across
    transitions (LU; a bridge's dip is by design), then the thinnest beat-CV margin
    (window CV minus the decks' own baseline CV; negative = steadier than the decks)."""
    loud, margin = 0.0, -1.0
    for t in qa.get("transitions", []):
        loud = max(loud, t.get("loudness_bump_lu", 0.0),
                   -t.get("loudness_dip_lu", 0.0) if t.get("mode") != "bridge" else 0.0)
        b = t.get("beat", {})
        if "window" in b and "ibi_cv" in b["window"] and "baseline_cv" in b:
            margin = max(margin, b["window"]["ibi_cv"] - b["baseline_cv"])
        loud += abs(b.get("phase", {}).get("phase_err_ms", 0.0) or 0.0) / 100   # kick flam tiebreak
    return (len(fails), round(loud, 2), round(margin, 3))


def phase_nudges(qa: dict, prev: Dict[int, float]) -> Optional[Dict[int, float]]:
    """QA measured B's kick ahead/behind A's at a blend swap -> shift B's swap by that much.
    None when no blend transition is off by more than 5 ms."""
    out, moved = dict(prev), False
    for k, t in enumerate(qa.get("transitions", [])):
        ph = t.get("beat", {}).get("phase", {})
        ms = ph.get("plan_phase_ms")
        if t.get("mode") == "blend" and isinstance(ms, (int, float)) and abs(ms) > 5:
            # B early in output (ms < 0) -> play earlier B content at the swap -> later kick
            out[k] = out.get(k, 0.0) + ms / 1000.0
            moved = True
    return out if moved else None


def main() -> int:
    ap = argparse.ArgumentParser(description="Stem-merged mashup builder")
    ap.add_argument("spec")
    ap.add_argument("--out", required=True,
                    help="OUT.mp3; never overwritten: each render becomes the next free OUT_vN.mp3")
    ap.add_argument("--songs-dir", default=str(ROOT / "data" / "songs" / "mashup"))
    ap.add_argument("--no-fx", action="store_true", help="skip the guest-vocal fx (duck / 2-4k dip / plate send)")
    ap.add_argument("--plan-only", action="store_true", help="print the plan, render nothing")
    ap.add_argument("--attempts", type=int, default=8,
                    help="max renders: bridge_style auto renders every style first; then on a failing gate "
                         "other window lengths and swap points +-4 bars (min = number of styles)")
    a = ap.parse_args()
    log = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
    try:
        spec = json.loads(Path(a.spec).read_text())
        if len(spec.get("tracks", [])) < 2:
            raise ValueError("spec needs at least 2 tracks")
        base = Path(a.out).expanduser().resolve()
        cache = base.parent / ".mashup-cache"
        tracks = [Track(src=t["src"], t_in=t.get("in"), t_out=t.get("out")) for t in spec["tracks"]]
        for t in tracks:
            prepare(t, Path(a.songs_dir), spec.get("lang"), cache, log)
        meta = {"tracks": [{"name": t.name, "path": str(t.path), "bpm": round(t.bpm, 2),
                            "key": t.a["key"]["camelot"], "lyric_lines": len(t.lines)} for t in tracks]}
        global SNAP
        variant = spec.get("variant", "mashup")
        if variant not in VARIANTS:
            raise ValueError(f"variant must be one of {sorted(VARIANTS)}, got {variant!r}")
        spec = VARIANTS[variant] | spec        # explicit spec keys override the variant preset
        SNAP = spec.get("snap", "phrase")
        if SNAP not in ("phrase", "downbeat"):
            raise ValueError(f"snap must be phrase|downbeat, got {SNAP!r}")
        bb, br = int(spec.get("blend_bars", 8)), int(spec.get("bridge_bars", 4))
        want = spec.get("bridge_style", "auto")
        if want not in ("auto", "bridge", "cut"):
            raise ValueError(f"bridge_style must be auto|bridge|cut, got {want!r}")
        auto = spec.get("moves", "auto") == "auto" and not a.plan_only
        wide = any(abs(B.bpm / A.bpm - 1) > MAX_VARISPEED for A, B in zip(tracks, tracks[1:]))
        styles = (["bridge", "cut"] if want == "auto" else [want]) if wide else ["bridge"]
        if a.plan_only:
            _, notes = plan(tracks, bb, br, styles[0])
            report = meta | {"transitions": notes}
            base.with_suffix(".plan.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
            print(json.dumps(report, ensure_ascii=False, indent=1))
            return 0
        # (blend_bars, bridge_bars, style, a_shift, b_shift): the spec as written in every style
        # first (auto = both, best QA wins), then other window lengths, then swap points +-4 bars
        tries = [(bb, br, s, 0, 0) for s in styles]
        tries += [(w, bl, s, 0, 0) for s in styles for (w, bl) in ((4, br), (bb, 4), (16, 4))]
        # +-4-bar shifts only where the user gave no time (owner: switches stay within USER_TOL)
        timed = any(t.t_out is not None or t.t_in is not None for t in tracks[1:]) or tracks[0].t_out is not None
        if not timed:
            tries += [(bb, br, s, sa, sb) for s in styles for (sa, sb) in ((-4, 0), (4, 0), (0, -4), (0, 4))]
        seen, uniq = set(), []
        for t in tries:   # a cut has no bridge length: drop duplicates that only differ there
            k = t[:1] + (t[1] if t[2] == "bridge" and wide else 0,) + t[2:]
            if k not in seen:
                seen.add(k)
                uniq.append(t)
        tries = uniq[: max(len(styles), a.attempts)]
        import moves as moves_mod
        moves_sel, rep_moves = None, []
        if auto:   # per-pair move choice (moves.py): audition candidates, mashup first on every qualifying pair
            moves_sel = []
            for k in range(len(tracks) - 1):
                mv, r = moves_mod.choose(sys.modules[__name__], tracks, k, moves_sel, log,
                                         base.parent / ".pairs-work", bb, br, want)
                moves_sel.append(mv)
                rep_moves.append(r)
                log(f"pair {k}: {r['recipe']}  ({r['why']})")
            tries = [(bb, br, "auto", 0, 0)]
            styles = ["auto"]
        best, versions = None, []
        tries = [t + ({},) for t in tries]
        n_try, n_nudge = 0, 0
        while n_try < len(tries) and n_try < max(len(styles), a.attempts) + 2:
            blend_bars, bridge_bars, style, sa, sb, nudge = tries[n_try]
            if best is not None and n_try >= len(styles) and not best[1] and not tries[n_try][5]:
                break                  # every style rendered and the best is clean
            n_try += 1
            out = next_version(base)   # plan() builds fresh clips per try; Track is read-only
            clips, notes = plan(tracks, blend_bars, bridge_bars, style, sa, sb, nudge, moves=moves_sel)
            for nt, r in zip(notes, rep_moves):
                nt.update({"move": r["move"], "recipe": r["recipe"], "why": r["why"], "candidates": r["candidates"],
                           "rejected": r["rejected"]} | ({"bleed": r["bleed"]} if "bleed" in r else {}))
            report = meta | {"blend_bars": blend_bars, "bridge_bars": bridge_bars, "bridge_style": style,
                             "a_shift_bars": sa, "b_shift_bars": sb, "transitions": notes}
            mix, ov = render(clips, log, {} if a.no_fx else None)
            report.update(ov)
            report.update(master(mix, out))
            report["output"] = str(out)
            report["duration_s"] = round(mix.shape[1] / SR, 2)
            out.with_suffix(".plan.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
            qa = run_qa(Path(report["lossless"]), out.with_suffix(".plan.json"), out.with_suffix(".qa.png"))
            report["qa"] = qa
            out.with_suffix(".plan.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
            fails = qa_fails(qa)
            sc = qa_score(qa, fails)
            log(f"version  {out.name}  blend {blend_bars} bridge {bridge_bars} {style} shift {sa}/{sb}  "
                f"score {sc}  QA fails: {fails or 'none'}")
            versions.append({"output": str(out), "bridge_style": style, "blend_bars": blend_bars,
                             "bridge_bars": bridge_bars, "a_shift_bars": sa, "b_shift_bars": sb,
                             "qa_fails": fails, "score": sc})
            report["phase_nudge_s"] = {str(k): round(v, 4) for k, v in nudge.items()}
            if best is None or sc < best[2]:
                best = (report, fails, sc)
            nx = phase_nudges(qa, nudge)
            if nx is not None and n_nudge < 2:   # kick-aligned re-render of this setup (max 2), next in line
                n_nudge += 1
                tries.insert(n_try, (blend_bars, bridge_bars, style, sa, sb, nx))
            for k2, nt in enumerate(notes if moves_sel else []):   # a mashup that fails in the full mix -> its audited fallback
                fbk = rep_moves[k2].get("fallback")
                if fails and fbk and moves_sel[k2]["kind"] in moves_mod.MASH_KINDS and any(
                        f.startswith(f"{nt['from']}->{nt['to']}") for f in fails):
                    moves_sel[k2] = fbk["move"]
                    rep_moves[k2] = fbk["report"] | {"mashup_failed": [f for f in fails if f.startswith(nt['from'])]}
                    tries.insert(n_try, (blend_bars, bridge_bars, style, sa, sb, {}))
                    break
        report, fails, _ = best
        report["qa_fails"] = fails
        report["versions"] = versions
        report["best"] = report["output"]
        print(json.dumps(report, ensure_ascii=False, indent=1))
        return 0
    except Exception as e:
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
