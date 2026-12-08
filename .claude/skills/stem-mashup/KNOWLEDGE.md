# stem-mashup knowledge base

Why each rule in `scripts/mashup.py` and `scripts/qa.py` exists. Grounded in the repo's DJ
wiki (`DJ/`): [[Phrasing & Structure]], [[EQ & Frequency Management]], [[Bass Swap]],
[[Stems Transition]], [[Live Mashup]], [[Harmonic Mixing & Camelot System]],
[[Beatmatching & Tempo]], [[Breakdown Transition]]. Change a number here and in code together.

## 1. Where to hand over

- **Phrase grid.** Dance and pop music changes on 8-bar (32-beat) phrases; a change off the
  grid sounds like a mistake even to people who can't say why. The planner snaps to 4-bar
  lines phase-locked to the analyser's 8-bar grid: 8-bar only is too coarse for short
  sections (a 30 s play of track 2), 4-bar still lands on a phrase half. CLAUDE.md s4.1
  prefers 8-bar lines, so an odd 4-bar line costs `ODD_LINE_PEN` (1.5, = 3 s of distance):
  an 8-bar line wins when it is clean and near, a 4-bar line when it is the only clean one.
- **Downbeat vs beat grid.** The analyser's downbeat list can sit a few ms off the tracked
  beats. Each swap downbeat is refined by the median offset (mod one beat) of the detected
  beats within +-2 beats, applied up to 60 ms; the plan logs it as `grid_resid_ms`. A larger
  residual means the grid is unsteady there (live percussion): reported, not corrected.
- **Sung = words + vocal-stem activity.** Whisper drops whole sung stretches (Kale Rang: no
  line 24.9-52.5 s although the vocal is continuous) and its line spans run 6-9 s, far
  coarser than the singing. "Sung" is therefore the union of Whisper WORD timings (grouped
  when < 0.3 s apart) and sustained activity of the vocal stem (50 ms RMS within 16 dB of
  the stem's own 95th percentile for >= 0.6 s, gaps < 0.25 s bridged, `lyrics.vocal_activity`).
  Breaths >= 0.25 s survive as the clean places to cut or enter. A looser gate (22 dB / 0.4 s)
  merged Kale Rang's 7.6-41.9 s into one block, which no cut could ever avoid.
- **Lyrics decide between grid lines.** The sung spans (vocal stem, so the beat doesn't
  confuse it) score each candidate: a span sung across the handover point = big penalty
  (cutting a word is the most audible error in a mashup); for B's entry the penalty grows
  with how long B's vocal then has to wait for the span end (a vocal-less hole drops
  loudness); a span starting right on B's swap = bonus (vocal pickup into the new track is
  the classic mashup moment). A middle track's entry is also capped so its own `out` still
  fits after its blend + 32-beat ramp.
- **User times are targets, not orders.** "Play till 1:04" -> nearest clean grid line,
  within +-12 s. Always report the actual time and why it moved.

### User times are hard limits (owner rule)

A switch never lands more than `USER_TOL` = 3 s from the time the user gave. Candidates are
the phrase lines in that window; if there are none, a downbeat in the window; else the exact
time. Retries do not shift user-timed switches. When the user's time would make a vocal line
get cut, the line is dropped: A's vocal leaves at the end of the line before it. The fade is
never moved into a word, and the switch is never moved away from the user's time. In bridge
mode the user's time is where B lands (A's drums go one bridge length earlier).
Spinback is allowed when it sounds right (owner); echo-out / filter-wash still not.

## 2. Vocal overlap rules ([[Live Mashup]], [[Stems Transition]])

1. One lead vocal at a time. A's vocal stem stays up until the end of its last line inside
   the transition window, then fades over half a beat. "Line" = sung span (s1), not a
   Whisper line.
2. B's vocal stem opens at the first moment after that fade which is not inside a B span;
   if a span is already running it waits for the span end. B never enters mid-word.
3. A vocal can ride over the other track's instrumental (a cappella over beat) when keys
   are compatible (Camelot score >= 0.6) - that is the mashup, and it is allowed.
4. A line that cannot avoid the cut (no clean grid line within range) is faded on the
   handover point and flagged in the plan (`crosses_line: true`); move the timing instead.

## 3. Low end ([[EQ & Frequency Management]], [[Bass Swap]])

- Two kicks + two bass lines below 120 Hz = mud and phase cancellation on any system.
- Blend: B's drums enter high-passed at 150 Hz (hats, snares, no kick) under A, B's bass
  stem stays muted; on the swap downbeat A's bass goes out and B's bass + full drums come
  in together (12 ms edge: click-free but still reads as a downbeat). A's drums ride
  another half-window, so the groove hands over smoothly while the sub swaps instantly.
- QA measures it: render-time bass buses low-passed at 120 Hz, both above -40 dBFS = clash;
  more than 0.25 s fails.

## 4. Tempo ([[Beatmatching & Tempo]])

- **<= 8 % gap (`MAX_VARISPEED`): blend mode.** B is tempo-mapped onto A's grid for the
  whole window (B's swap downbeat on A's swap downbeat, so the grids are phase-locked), then
  ramps back to its native tempo in 32 one-beat steps (the repo's 32-micro-step rule).
  Key-locked: `vocals`, `other` and `bass` go through `rubberband --fine` (R3) with
  `--centre-focus` and one `--timemap` per stretched span (`scripts/stretch.py`, follows the
  same piecewise map as the gains; rate-1 spans are copied sample-exact). `drums` stay
  varispeed (`KEYLOCK_STEMS`, env `STEM_MASHUP_KEYLOCK`): a kick shifted 2-8 % in pitch is not
  heard, a smeared transient is. Measured on the 2.2 % Gallan->Kale Rang blend (B stems,
  32 s span): pitch error of `other` / `vocals` vs untouched B -0.37 / -0.32 semitone with
  varispeed -> 0.00 / -0.08 with R3 (same at a 7.3 % test gap: -0.25..-0.45 -> 0.00..-0.06);
  timing vs varispeed within 0.2 ms (drums, bass, other). Cost: onset-strength crest of the
  stretched stems 3-4 % lower at 2 %, bass ~10 % lower at 7 % (slight transient softening).
  Full-render QA of that blend, varispeed -> R3: beat IBI CV 0.038 -> 0.031, loudness dip
  -5.5 -> -5.2 LU, bump +2.5 -> +3.0 LU (unexplained, still within the 3 LU gate). Gotcha:
  without `--centre-focus` R3 decorrelates the channels (vocal side/mid ratio 0.15 -> 0.73,
  centre vocal loses 2 dB in the mono sum), so it is always passed. `--formant` is passed
  for vocals but only matters when pitch moves. Not verified: >8 % gaps, drums via R3 (it
  measured 7 % lower transient crest and -0.9 dB level, hence varispeed).
- **> 8 % gap: bridge mode, no stretch.** A's drums fade out over half the window, A's
  bass by the bridge; then a drumless bridge of `bridge_bars` bars (B's bar length) where
  only A's melody + vocal tail and B's melody + vocal play - with no drums there is no grid
  for the ear to lock to, so the tempo change is not heard. B's drums + bass land together
  on B's phrase downbeat, preferably where B's energy rises (drop / chorus). This replaces
  echo-out: a smooth stem merge, no FX tail.
- **Bridge style `bridge` (default 4 bars).** Only ONE melody bed at a time across the
  bridge: A's `other` fades out over the first half, B's comes in over the second half. Two
  melodies on two tempo grids overlapping is what made the old 2-bar bridge sound smeared.
- **Bridge style `cut`.** A quick cut on A's phrase downbeat -> B's phrase downbeat, all
  stems, 4 ms edges (A out ending on the downbeat, B in ending on it so its kick survives).
  Allowed only where A has no sung span across the cut (`pick_exit`, line must lie ahead of
  what A already played). `bridge_style: auto` renders both and keeps the better QA; QA
  tags a cut as mode `bridge` (flux gate waived) with a 1 s window, so for a cut the
  loudness step and click gates are the ones that judge it, the beat gate is skipped.
  Ear still decides: a cut between two moods is a taste call.

## 5. Gain staging

- Loudness-match before summing: each track gets a trim (clamped +-6 dB) so its median
  BS.1770 short-term loudness over the played part equals track 1's. Without it a louder
  master makes B "jump" at the swap (measured +3.1 LU before the fix).
- Equal-power (sin/cos) gain curves for every fade, so two decks crossing keep constant
  perceived level.
- Master chain (`scripts/master.py`): 25 Hz HPF, then ONE static gain to -9.5 LUFS
  integrated (BS.1770-4 gated, own implementation on `qa.kweight`; no pyloudnorm in the
  venv), then a linked-stereo lookahead true-peak limiter (4x oversampled detector, 5 ms
  lookahead, 80 ms release) with ceiling -1.0 dBTP. The ceiling is checked on the decoded
  mp3 AND the FLAC (mp3 adds inter-sample overs) and backed off until both clear -1.0 with
  margin. The old ffmpeg `loudnorm` (-11 target, TP -1.5) fell back to dynamic mode when the
  peak limit bound, so v5 landed at -7.6 LUFS median short-term and the 3 s gain riding
  moved across the transitions. New result on the same spec (varispeed and R3 renders):
  integrated -9.50 LUFS, LRA 8.4 / 8.8 LU, true peak -1.0 dBTP (FLAC) / -1.03 (decoded mp3),
  limiter max gain reduction 0.2-1.6 dB, <= 0.02 % of time over 1 dB (final render
  `mashup_v6`: -9.50 LUFS, LRA 8.76, -1.17 / -1.01 dBTP, QA peak gate passes). QA's median short-term LUFS
  reads -10.7 (lower than integrated because the intro/bridge sections are quieter). The
  limiter itself was only stress-tested on v5 pushed to -6.5 LUFS (2.3 dB max reduction,
  41 % of time over 1 dB): -9.5 is the level that leaves it nearly idle.

## 5b. Audio quality ("upscale where possible")

- Source: YouTube's best stream is opus ~140 kbps / 48 kHz (AAC 130k fallback). `fetch`
  takes `bestaudio` and decodes it once to FLAC. The repo downloader's 320k mp3 is a second
  lossy generation of the same stream: bigger file, less detail. Never re-encode sources.
- Processing stays float32 end to end; one resample (Demucs/analysis at 44.1 kHz).
  Upsampling to 48/96 kHz adds no information, so it is not done.
- Deliverable: 24-bit FLAC master; the 320k mp3 (LAME `-q:a 0`) is encoded once from it.
  QA runs on the FLAC.
- Ensemble separation (`scripts/separate.py`, NOT adopted): htdemucs_ft stems averaged with
  a second Demucs model (`mdx_extra`, run on MPS, ~4 min for a 4.6 min song). Tested on
  Kale Rang Da Paranda. The brief's metric (vocal-stem RMS in Whisper no-word gaps) is
  unusable here: Whisper finds 3 sung spans in the song (27-65 words), so the "gaps" are
  mostly singing (gap level -20 dBFS vs sung -17.6 for every candidate), and a mask taken
  from the ft stem itself makes ft look perfect by construction. Used instead, vocal stem
  bleed from other stems (relative to its own level): energy < 120 Hz (bass/kick) ft -45.7
  dB, mdx_extra -37.6, ensemble -42.4 (worse); 8-16 kHz (hats) -42.6 / -43.0 / -43.9 (1.3 dB
  better); energy after vs before drum onsets +1.27 / +1.20 / +1.26 dB (no change). Sung
  level unchanged (-18.7 / -18.5 / -18.7 dBFS). Sub bleed gets worse, hats barely better ->
  not adopted; `prepare()` still uses the repo's htdemucs_ft set. Not tried: `htdemucs`
  as the second model (a fine-tune of the same net, little diversity expected), a second
  song. mdx_extra weights downloaded without HF auth.
- Not done on purpose: "AI upscaling" / bandwidth extension (AudioSR etc.); no
  `scripts/upscale.py`. Checked 2026-12: `audiosr` 0.0.7 pins `numpy<=1.23.5`,
  `librosa==0.9.2`, `transformers==4.30.2` and pulls gradio + phonemizer (needs system
  espeak); the venv runs numpy 1.26 with torch 2.15 and the repo's other deps, so it would
  need its own venv, and its checkpoint is a multi-GB download. It also synthesises highs
  that were never there and on a full mix tends to add hiss and sibilance. Not needed
  here: the v5 master already measures 21 kHz bandwidth (-60 dB re 1-4 kHz; 16-20 kHz band
  at -34 dB re total), so there is no hole to fill. Only add it, in a separate venv, if the
  user asks for it by name.
- Existing repo engine `app/music_brain/render/mashup_mix.py` is the library auto-chain
  mashup (picks songs from the atlas, 16-bar cores). This skill is the user-timed,
  URL-in counterpart; share rules with it, not code paths.

## 6. QA gates (`scripts/qa.py`)

| gate | measure | fail when |
|---|---|---|
| peak | sample peak, samples >= -0.1 dBFS | >= 10 clipped samples |
| loudness flow | 3 s K-weighted short-term loudness inside window vs median of 8 s either side | dip < -3 LU or bump > +3 LU |
| beat continuity | librosa onset beat tracking, inter-beat-interval CV in the overlap | CV > own-deck baseline + 0.02, or tempo off both decks (incl. x0.5/x2) |
| phase (inside `beat.phase`) | blend only. Each deck's drums-stem onset grid mapped to output time through the plan: `plan_phase_ms` = B's kick vs A's kick at the swap; `render_lag_*` = how late the rendered mix's onsets are vs that deck's planned drum template; `render_rel_ms` = B - A | abs(`render_rel_ms`) or abs(`phase_err_ms` = plan + render) > 20 ms |
| seam clicks | max abs first difference +-10 ms around each automation edge / 99.9th percentile | ratio > 4 |
| spectral jump | spectral-flux z-score at the swap (blend only) | z > 4 |
| sub / vocal clash | render-time stem buses | > 0.25 s |

Why baseline-relative beats: live percussion (dhol, bhangra, breaks) tracks noisily on its
own - a solo dhol section measured CV 0.09 - so a fixed threshold fails clean mixes. A flam
or a drifting grid in the overlap shows up as CV well above both decks' own solo CV (the
locked blend measured 0.017).

Why a phase gate on top: the beat tracker forces even spacing, so a deck 30 ms late (a flam)
barely moves the CV. Validation (scratch render, B's audio delayed 30 ms against its plan):
`render_rel_ms` +30.1, gate fails; mashup_v5 `render_rel_ms` +0.1, `plan_phase_ms` -16.9
(B's kick lands ~17 ms ahead of A's, just inside the 20 ms limit - the analysis downbeat error
of a single swap anchor). A's dhol has a double hit 16 ms apart, so kick position is the
cluster centroid, not a single peak. A mix-only estimator (no stems) was tried and rejected:
+-15 ms noise on dense percussion, worse than the 20 ms limit.

## 7. Known limits

- QA cannot judge taste: lyric meaning clashes, cultural fit, whether a cut "feels" right.
  Listen to every transition before handing it over.
- Whisper text in Gurmukhi/Devanagari for Punjabi/Hindi is rough; only the timings are used.
- The analyser can halve/double BPM on dhol-heavy tracks; check `bpm` in the plan and
  correct the spec timings if a grid looks 2x off.
- Fixed: `app/sim/stem_capture._stem_dir` (used by `agent_bridge stem-preview`) now looks
  in `data/cache/songs/<id16>/stems/<model>/` first, then the old flat
  `data/cache/stems/<sha256>_<model>/`. This skill does not use stem-preview.
- Phase gate is blend-only and needs the source songs under `data/songs/` (found by the
  plan's track name, or a `path` key on the plan track) with a cached drum stem; otherwise
  it reports `skipped` + a warning and does not fail.

## 8. Per-pair move choice (`scripts/moves.py`, `moves: "auto"`)

Each transition gets its own move. For pair k: build the cookbook candidates the renderer can play,
drop the banned (Echo Out, filter / reverb / stutter / loop), plan each on the full track list
(`plan(..., moves=)`), apply hard gates, audition the survivors as A 20 s -> B 20 s snippets through the
real `render` + master + `qa.py`, score, keep the best. Recipe -> move: Basic / Bass Swap / Long Blend
-> `blend` (4 / 8 / 16 bars); Acapella Overlay / Live Mashup -> `overlay` / `overlay_b`; Quick Cut ->
`cut`; Quick Cut + fill -> `cut_fill` (A's kick + sub leave 1 B-bar early, B's own previous bar of
drums leads into its downbeat); Backspin -> `backspin`; Tempo Bridge -> `bridge`; Drop Swap only when
B has a drop within the user's time +-3 s and Camelot >= 0.8 (none on the test set; Double Drop is
not built).

**Mashup is the default (owner).** Gates: Camelot >= 0.6, tempo gap <= 8 %, switch within USER_TOL, no
sung word cut, one lead vocal at a time, guest vocal >= 4 bars (`OVER_MIN_BARS`). A qualifying pair
auditions the mashups first; one with clean snippet QA wins outright, blends / cuts are only
auditioned when none is clean. After the full render, a mashup that fails full-mix QA is swapped for
its audited fallback and re-rendered (`mashup_failed` lists the gate). Both directions exist:
`overlay` (A's vocal rides over B's beat until the last line that ends cleanly; B's vocal then
follows over the same beat = the trade) and `overlay_b` (B's vocal enters over A's beat before the
swap; A's vocal must have left on a clean line end; a vocal-less hole > 2 beats rejects it).
Other gates: `forced_vocal_fade`, `a_choice.crosses_line` for cuts / spins / bridges, B entering
mid-word on a cut / spin, the user's time +-3 s.

**Cost** (lower wins): 100 per failing QA gate + 2 x loudness bump above 1.5 LU + 0.05 x |kick phase ms|
+ (60 - matcher score) / 20 + 4 x energy penalty (B's first 2 bars vs A's last 2 bars; 1 per 0.1 fall;
+1 for a drop landing after a dip) + 2 x section penalty (never cut a build; cuts want A's section
end and B's section start; bridge wants B drop / build / verse). Matcher score:
`RecipeMatcher.score_pair(..., snap_to_phrase=False)` at the planned switch times, not
`resolve_candidate`: that snaps a user time to the 8-bar grid and moved the 102 s entry to 96.5 s.
The score is identical for most recipes on this pair: a weak prior.

**Measured on spec_hq (Gallan -> Kale Rang -> Aaj Sajeya), v8 -> `pairs/mashup_v2`:**
- Pair 1 (Camelot 0.75, gap 2.2 %): v8 = plain blend. New = `overlay`: Gallan's vocal (64.3-77.8 s,
  6.9 bars) over Kale Rang's drums + bass + other from its 11.6 s line; B's vocal enters at 80.0 s.
  QA clean: loudness dip -2.6 / bump +0.8 LU (gate 3), kick plan phase -21.1 -> -0.8 ms after the
  nudge (|err| 2.4 ms; v8 -16.0), clicks 0.99, integrated -9.5 LUFS.
  **A 16-32 bar mashup is NOT feasible on this pair**: Kale Rang only plays from its first usable
  line (11.6 s) to the user's out (42 s), the lock window + 32-beat ramp back to native take 15.7 s,
  leaving 7 bars, and Gallan's line ends after 6.9 bars. Later B lines (19 / 28 / 35 s) leave 0 bars.
  `overlay_b` is rejected: Gallan sings 31.7-59.4 s, so its vocal would have to leave 11-15 s before
  B's enters (hole).
- Pair 2 (gap 30.4 %): mashup / blend not feasible (tempo gate). Audition costs: Tempo Bridge 4 bars
  18.64, 2 bars 18.64, cut 18.80, backspin 18.80, cut + 1-bar drum fill 19.73, all QA clean; energy
  0.67 -> 0.16 for all (B lands in a breakdown at the user's 102 s). Bridge wins by 0.16 = a tie; ear
  decides. Backspin: A's last 0.75 beat reversed at rate 2 -> 0, last 12 % faded; a 30 % fade left
  silence before B's kick and failed the click gate (ratio 8.5), the 12 % fade passes.
- Loudness dip of the first mashup render was -3.4 LU (fail): Kale Rang's intro beat is quieter than
  Gallan; fixed by `OVER_GAIN` 1.3 (+2.3 dB) on the guest acapella.

**Vocal bleed.** `moves.bleed` (instrumental stem vs its vocal stem, 200-4000 Hz, projection
g = <x,v>/<v,v>) and, inside `render`, the leak of the instrumental track's own vocal inside the
ducked `other` (`fx.duck_*.own_vocal_leak_dbfs_before/after`): Kale Rang's `other` under Gallan's vocal
-82.6 -> -85.8 dBFS (-3.2 dB) with the duck. Linear projection sees almost no vocal in htdemucs_ft
`other`, so the duck mostly buys melody space. Not measured: non-linear (spectral) leak.

**Guest vocal fx** (`render(fx=)`, `--no-fx`). Per 10 ms frame: guest = vocal envelope x (own beat
stems < 0.3) x (another track's beat > 0.5). Duck: the other track's `other`, 300-4000 Hz -4 dB and
2-4 kHz a further -2.5 dB, one-pole 2 / 20 frame attack / release (item "vocal space" = the 2-4 kHz
part; drums / bass untouched). Glue: plate (decorrelated decaying noise, RT60 0.7 s, 20 ms pre-delay,
returns high-passed at 300 Hz) at -18 dB, guest vocal only (12.5 s here). fx on vs `--no-fx` on the
same moves: dip -2.6 vs -2.5 LU, bump 0.8 vs 1.0, clicks 0.99 vs 0.99, -9.5 LUFS both, QA clean both:
kept. By ear: not judged (no listening here).

**Kick alignment** always runs: after any blend / mashup render `phase_nudges` shifts B's swap by the
measured offset when > 5 ms and re-renders (max 2). Before, a clean first render stopped the loop and
the -19 ms kick (inside the 20 ms gate) stayed: -19.0 -> 2.4 ms |phase_err|.

**Energy at the mashup** (analysis curve): Gallan 0.78 -> Kale Rang 0.45 under the guest vocal; the
instrumental's section cannot be chosen on this pair (above); B's drums stay at gain 1.0.
