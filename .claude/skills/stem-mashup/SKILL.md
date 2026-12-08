---
name: stem-mashup
description: Build a smooth stem-merged mashup / mini-mix from YouTube (or local) tracks on demand - download, analyse, Demucs 4-stem split, Whisper lyric timing, lyric-aware handover points, stem-by-stem blend or drumless bridge, level-matched master, waveform QA. Use when the user gives 2+ songs (URLs or files) with optional "play till / start at" times and asks for a mashup, blend, mix, medley or stem transition between them.
---

# stem-mashup

Turns a list of songs + rough timings into one continuous, professionally blended mix,
using only this repo's engine (`app/music_brain`) plus the scripts in `scripts/`.
Read `KNOWLEDGE.md` before changing any rule; it holds the why for every number.

## Run it

All commands from the repo root with the repo venv.

1. Write a spec (any directory; outputs go next to `--out`):

```json
{"lang": "pa", "blend_bars": 8, "bridge_bars": 4, "bridge_style": "auto",
 "tracks": [
   {"src": "https://music.youtube.com/watch?v=AAAA", "out": 64},
   {"src": "https://music.youtube.com/watch?v=BBBB", "out": 42},
   {"src": "/abs/path/song.mp3", "in": 102}]}
```

   - `out` = where that song hands over (its "play till"), `in` = where it lands (its
     swap downbeat). Both are song seconds; both get snapped to a 4-bar line, nudged
     away from sung lines. Omit either to let the planner choose.
   - The first track's `in` = where playback starts (default 0:00).
   - `lang`: Whisper language for every vocal (`pa`, `hi`, `en`, ...). Set it for any
     non-English vocal: auto-detect on a dense mix often says `en` and then drops every
     line. `null` = auto.
   - User timings like "1:04" mean 64. "Play till 0:42" is `out: 42`. A bare time on a
     later track is its `in`. Ask only if a time could mean either and the songs give
     no hint.

   - `bridge_bars` (default 4): drumless bridge length for tempo gaps > 6 %.
     `bridge_style` (default `auto`) picks how a wide-gap transition is made: `bridge`
     (drumless bridge, A's drums/bass out, ONE melody bed at a time: A's out, then B's in,
     B's drums + bass land together) or `cut` (clean cut on A's phrase downbeat -> B's phrase
     downbeat, A's last sung span finished, 4 ms edges on every stem). `auto` renders both and
     keeps the better QA. Blend (gap <= 6 %) transitions ignore both keys.
   - `moves` (default `auto`): per-pair move choice (`scripts/moves.py`, KNOWLEDGE.md s8). Every pair
     that passes the mashup gates (Camelot >= 0.6, tempo gap <= 8 %, one vocal at a time, no cut word,
     switch within 3 s of the user's time) tries a **true mashup first**: one track's vocal over the
     other's instrumental (`overlay` = A's vocal over B's beat after the swap, `overlay_b` = B's vocal
     over A's beat before it). It is kept whenever its QA is clean; otherwise the pair falls back to
     blend / cut / cut + drum fill / backspin / bridge, whichever scores best, and the plan says which
     gate failed. `moves: "legacy"` = the old per-style flow (`bridge_style`).
   - `out` is the swap point (A's bass leaves), not the end of audibility: A's melody and
     vocal tail run up to `window_out_s[1]`. The last track's `out` is ignored (plays to the
     end); a middle track may have both `in` and `out`.

2. Plan first (no audio render, but first run still downloads, runs Demucs and Whisper -
   minutes per new song; cached after) and sanity-read the handovers:

```bash
.venv/bin/python .claude/skills/stem-mashup/scripts/mashup.py SPEC.json --out OUT.mp3 --plan-only
```

   Check per transition: `mode`, `a_swap_song_s` / `b_swap_song_s` vs the targets,
   `vocal_out_s` < `vocal_in_s` (one lead vocal at a time), `a_choice.crosses_line: false`,
   `forced_vocal_fade: false`, `key_score` (< 0.6 -> `melody_staggered: true`), `style`
   (`blend` | `bridge` | `cut` | `cut_fill` | `backspin`), `move` / `recipe` / `why` / `candidates` /
   `rejected` (every candidate with its gate or score), `over_vocal_bars` (mashup length),
   `vocal_hole_s`, `a_choice.bars_8` / `b_choice.bars_8` (false = odd 4-bar line,
   chosen only when no clean 8-bar line is near), `grid_resid_ms` (swap downbeat vs the median
   of the local detected beats; applied when <= 60 ms, otherwise the grid is unsteady there:
   listen). A cut's `window_out_s` is a 1 s window around the cut.
   `*_song_s` = song seconds; `window_out_s`, `swap_out_s`, `vocal_*_s`, `bridge_out_s` =
   output-timeline seconds. In bridge mode `a_swap_song_s` is where A's drums+bass are gone;
   B lands at `swap_out_s`.

3. Render (QA runs automatically):

```bash
.venv/bin/python .claude/skills/stem-mashup/scripts/mashup.py SPEC.json --out OUT.mp3
```

   Every render is a new version `OUT_vN.mp3` + `OUT_vN.flac` (24-bit master) +
   `OUT_vN.plan.json` (plan + `qa`) + `OUT_vN.qa.png`, N = highest existing + 1; nothing
   is overwritten. `bridge_style: auto` renders every style first. If the best still fails a
   gate it re-renders automatically (`--attempts`, default 8, never fewer than the number of
   styles): other window lengths (blend 4, bridge 4, blend 16 / bridge 4), then A's / B's swap
   target +-4 bars, each in each style and each as its own version, stopping at the first
   clean one. Every version is scored (fewest failing gates, then largest loudness bump/dip,
   then thinnest beat-CV margin); the printed report is the best one, `best` is its path,
   `qa_fails` lists what still fails and `versions[]` lists every render with its score. If
   gates remain, move a timing by hand or fix `lang` and run again; never ship a failing
   gate without telling the user which one and why.

   After any code or rule change to this skill, re-run the last spec so the user gets a
   new version automatically.

4. Report to the user: output path, per transition the mode + actual swap times vs what
   they asked (and why it moved: phrase grid, sung line), the QA table, and `open OUT.mp3`
   on macOS.

## Scripts

| script | does |
|---|---|
| `scripts/mashup.py` | spec -> download (`downloader/downloader.py`) -> `agent_bridge.analyze` -> `agent_bridge.separate` (4 stems) -> `lyrics.py` -> plan -> render from stems -> master. Writes `OUT.mp3` + `OUT.plan.json`. |
| `scripts/moves.py` | per-pair candidate moves (cookbook recipe -> renderable move), hard gates, 20 s + 20 s audition renders through the real renderer + QA, cost = QA fails + loudness + kick phase + energy flow + section fit + matcher score; vocal-bleed measurement. `choose()` returns the move, why, every rejected / audited candidate and an audited fallback. |
| `scripts/lyrics.py` | Whisper on a vocal stem through `analysis/lyrics_asr.py`. Backend auto: **mlx on Apple Silicon**, faster-whisper CUDA on a GPU box, faster-whisper CPU otherwise. Model = repo default `large-v3-turbo` (`$LYRICS_ASR_MODEL` overrides). Adds a forced-language wrapper, `vocal_activity` (vocal-stem RMS gate) and `sung_spans` (words + activity). Whisper cached under `OUT dir/.mashup-cache/lyrics/`. |
| `scripts/qa.py` | Waveform analysis of the result: peak/clipping, BS.1770 short-term loudness through each transition, beat steadiness vs each deck's own baseline, seam clicks, spectral-flux at the swap, sub-bass and vocal overlap from the render buses. |

## Hard rules (enforced in code, see KNOWLEDGE.md)

- Never two tracks' sub-bass or kicks at once: bass + kick swap on one downbeat (12 ms
  edge); the outgoing hats ride 1 bar high-passed at 150 Hz.
- Key: Camelot score (repo table + diagonal 0.75) < 0.6 -> melody stems never overlap.

- Never two lead vocals at once: A finishes its line, B opens only outside a sung span.
- "Sung" = Whisper WORD timings plus sustained activity of the vocal stem itself (Whisper
  drops whole stretches), not the 6-9 s line spans.
- Handover points on the phrase grid (4-bar lines, 8-bar lines preferred), never inside a
  sung span, refined onto the local beat grid.

Not yet enforced (check by ear): whether a vocal-stem bleed (Demucs leakage, backing chants)
counts as "sung" when it should not (it blocks cuts and delays B's vocal), grid drift beyond
60 ms (reported in `grid_resid_ms`, not corrected).
- Mashup default: every qualifying pair tries vocal-over-instrumental first (see `moves`). Guest vocal
  fx (on by default, `--no-fx` off): while a vocal is the guest the beat track's `other` is ducked
  4 dB in 300 Hz-4 kHz and a further 2.5 dB in 2-4 kHz by the vocal's envelope, and the guest gets a
  -18 dB, 20 ms pre-delay, 300 Hz-high-passed plate send. Overlay guest vocal is +2.3 dB.
- Kick phase: after every render the measured B-vs-A kick offset on a blend / mashup is nudged out
  (up to 2 re-renders), target |plan_phase| < 5 ms.
- Tempo gap <= 6 %: varispeed blend onto A's grid, then a 32-step beat ramp back to native.
  Gap > 6 %: drumless bridge (one melody bed at a time) or a clean phrase-downbeat cut
  (`bridge_style`), no stretching. No echo-out or filter-wash exits; a backspin (A's last 0.75 beat reversed and
  slowing, B on its downbeat) is allowed when it scores best.
- Every track level-matched to the first (median short-term LUFS) before summing.
- Master: 25 Hz HPF, loudnorm -11 LUFS / TP -1.5, limiter ceiling -2 dBFS.

## Environment notes

- Needs: `.venv` with librosa, scipy, demucs, mlx_whisper or faster_whisper; `ffmpeg`, `yt-dlp`.
- Demucs + Whisper are the slow steps (minutes per song first time); both cache by audio hash.
- Shell allowlist blocks the `rubberband` CLI here, so tempo matching is varispeed
  (resample), which is why the stretch limit is 6 %.
- Downloads are untrusted files: each URL gets its own directory under `--songs-dir`.

## Variants

Set `"variant"` in the spec. Any key you write explicitly overrides the preset.

| variant | use when | preset |
|---|---|---|
| `mashup` (default) | a listening / DJ mashup | per-pair move choice, vocal-over-beat mashup first where key/tempo gates pass, phrase-line switches, 8-bar blends |
| `dance` | a choreographed dance performance | songs as recorded, nearest-downbeat switches, 2-bar blend on small tempo gaps, clean cut otherwise |

Ask which one when the user does not say. "Dance", "performance" or "choreography" means `dance`.

### Dance variant

For choreography, the music the dancers rehearsed must stay as recorded. Each switch lands on the downbeat nearest the user's time. Tempo matching happens only on
small gaps (a 2-bar blend); wide gaps get a clean cut. There are no overlays, drumless
bridges or added FX, so each song keeps its own energy. A loudness-dip QA fail is expected
when the user's time starts on a quiet intro: compare the dip with the song's own level
there before treating it as a fault.
