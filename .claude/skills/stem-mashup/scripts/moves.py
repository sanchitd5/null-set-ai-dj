"""Per-pair transition choice for stem-mashup (KNOWLEDGE.md s8).

    choose(M, tracks, k, prior, log, work) -> (move dict, report dict)

`M` is the mashup module (plan / render / master / run_qa / Track helpers), passed in so this file
never imports it. For pair k it builds the candidate moves the repo cookbook names and this renderer
can play, drops the banned ones and any that break a hard gate, auditions the survivors as 20 s + 20 s
snippets through the real renderer + QA, scores them and returns the winner plus every rejected
candidate with its numbers.

Owner rules: a pair that passes the mashup gates (Camelot >= 0.6, tempo gap <= 8 %, one vocal at a
time, no cut word, switch within USER_TOL) tries a vocal-over-instrumental mashup FIRST and keeps it
whenever its QA is clean; blend / cut / bridge / backspin are the fallbacks (the gate that failed is
reported). Never offered: Echo Out, filter / reverb / stutter / loop moves.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

BANNED = ("Echo Out", "Filter Transition", "Reverb Transition", "Stutter Transition", "Loop Roll",
          "Loop Transition", "Fake Drop")
MASH_KINDS = ("overlay", "overlay_b")
SNIP_S = 20.0            # audition length each side of the swap
MAX_AUDITION = 5         # non-mashup candidates rendered per pair
TOP_MASH = 3             # mashup candidates rendered per pair


# ----------------------------------------------------------------- candidate menu

def early_b(M, B) -> List[float]:
    """B's landing lines to try under a guest vocal (free B time only): every 4-bar line from the planner
    floor (after 2 bars) up to 36 s in, best energy under the vocal wins on the score. The cap on how
    long the vocal can ride (B's own out minus the ramp) filters the late ones out in the plan."""
    g = [float(x) for x in M.grid4(B) if 2 * B.bar + 0.5 < x <= 36.0]
    return g[:6] or [2 * B.bar + 0.5]

def menu(M, A, B, a_t: Optional[float], b_t: Optional[float], want: str = "auto") -> Tuple[list, list]:
    """-> ([(recipe, move)], [{"recipe", "why"}]) from tempo gap, key and the user's times."""
    gap, key_s = abs(B.bpm / A.bpm - 1), M.key_score(A, B)
    out, skip = [], []
    wide = gap > M.MAX_VARISPEED
    if not wide:
        for name, bars in (("Basic Blend", 4), ("Bass Swap", 8), ("Long Blend", 16)):
            out.append((name, {"kind": "blend", "blend_bars": bars}))
        if key_s >= M.KEY_SAFE_MIN:
            bts = [None] if b_t is not None else early_b(M, B)
            for bt in bts:
                out.append((f"Acapella Overlay (A vocal over B beat{'' if bt is None else f' from B {bt:.0f}s'})",
                            {"kind": "overlay", "blend_bars": 4, "over_bars": 32}
                            | ({} if bt is None else {"b_target": bt})))
            for pre in (16, 8):
                out.append((f"Live Mashup (B vocal over A beat, {pre} bars)",
                            {"kind": "overlay_b", "blend_bars": 2 * pre}))
        else:
            skip.append({"recipe": "Acapella Overlay / Live Mashup", "why": f"Camelot {key_s} < {M.KEY_SAFE_MIN}"})
        # drop landing: B's drop inside the user's window (or any, when B's time is free)
        for d in (B.a.get("drops") or []):
            ok = b_t is None or abs(d["start"] - b_t) <= M.USER_TOL
            if ok and key_s >= 0.8:
                out.append(("Drop Swap", {"kind": "blend", "blend_bars": 4, "b_target": float(d["start"])}))
        if not any(r == "Drop Swap" for r, _ in out):
            skip.append({"recipe": "Drop Swap / Double Drop", "why": "no B drop within the user's time +-3 s (or key < 0.8)"})
    else:
        skip.append({"recipe": "Acapella Overlay / Live Mashup / Blends",
                     "why": f"tempo gap {gap:.1%} > {M.MAX_VARISPEED:.0%} (stem mashup / key-locked blend need a locked grid)"})
        out.append(("Tempo Bridge", {"kind": "bridge", "blend_bars": 8, "bridge_bars": 4}))
        out.append(("Tempo Bridge (2 bars)", {"kind": "bridge", "blend_bars": 8, "bridge_bars": 2}))
    out.append(("Quick Cut", {"kind": "cut"}))
    out.append(("Quick Cut + drum fill (B's bar into its downbeat)", {"kind": "cut_fill"}))
    out.append(("Backspin (Spinback)", {"kind": "backspin"}))
    if want in ("bridge", "cut") and wide:
        out = [(r, m) for r, m in out if m["kind"] == want]
    return out, skip


# ----------------------------------------------------------------- hard gates + soft costs

def gate(M, A, B, mv: dict, n: dict, a_t: Optional[float], b_t: Optional[float]) -> Optional[str]:
    """Why this planned candidate may not be used (None = passes)."""
    kind = mv["kind"]
    if n["forced_vocal_fade"]:
        return "a lead vocal would be faded inside a sung line"
    if kind in ("cut", "cut_fill", "backspin", "bridge") and n["a_choice"]["crosses_line"]:
        return "A's sung word is open at the cut"
    if kind in ("cut", "cut_fill", "backspin") and M.crosses(B.spans, n["b_swap_song_s"]):
        return "B would enter mid-word"
    if kind == "overlay" and n["over_vocal_bars"] < M.OVER_MIN_BARS:
        return f"A's vocal rides only {n['over_vocal_bars']} bars over B's beat (< {M.OVER_MIN_BARS})"
    if kind == "overlay_b":
        if n["over_vocal_bars"] < M.OVER_MIN_BARS:
            return f"B's vocal rides only {n['over_vocal_bars']} bars over A's beat (< {M.OVER_MIN_BARS})"
        if n["vocal_hole_s"] > 2 * A.beat:
            return f"vocal-less hole of {n['vocal_hole_s']} s between A's vocal leaving and B's entering"
    if a_t is not None and kind != "bridge" and abs(n["a_swap_song_s"] - a_t) > M.USER_TOL + 0.25:
        return f"A's switch {n['a_swap_song_s']:.1f}s is more than {M.USER_TOL}s from the user's {a_t}"
    if b_t is not None and "b_target" not in mv and abs(n["b_swap_song_s"] - b_t) > M.USER_TOL + 0.25:
        return f"B's landing {n['b_swap_song_s']:.1f}s is more than {M.USER_TOL}s from the user's {b_t}"
    return None


def _sec(t, x: float) -> str:
    for s in t.a.get("sections") or []:
        if s["start"] <= x < s["end"]:
            return str(s["label"])
    return "?"


def _sec_edges(t, x: float) -> Tuple[float, float]:
    for s in t.a.get("sections") or []:
        if s["start"] <= x < s["end"]:
            return float(s["start"]), float(s["end"])
    return x, x


def flow_costs(M, A, B, kind: str, n: dict) -> Tuple[float, float, dict]:
    """(energy cost, section-fit cost, numbers). Energy: B's first 2 bars vs A's last 2 bars; a fall
    costs 1 per 0.1; a drop landing after a dip costs 1. Section: a build is never cut off, and cuts /
    spins want A's section end and B's section start under them."""
    a_s, b_s = n["a_swap_song_s"], n["b_swap_song_s"]
    ea = float(np.mean([M.energy_at(A, a_s - x) for x in np.linspace(0, 2 * A.bar, 5)]))
    eb = float(np.mean([M.energy_at(B, b_s + x) for x in np.linspace(0, 2 * B.bar, 5)]))
    step = eb - ea
    e_pen = max(0.0, -step - 0.08) / 0.1
    sa, sb = _sec(A, a_s - 0.5), _sec(B, b_s + 0.5)
    if sb == "drop" and ea < 0.3:
        e_pen += 1.0
    s_pen = 0.0
    if kind in ("cut", "cut_fill", "backspin"):
        s_pen += 2.0 if sa == "build" else 0.0
        s_pen += 0.5 * (_sec_edges(A, a_s - 0.5)[1] - a_s > 4 * A.bar) + 0.5 * (b_s - _sec_edges(B, b_s + 0.5)[0] > 4 * B.bar)
    if kind == "bridge" and sb not in ("drop", "build", "verse"):
        s_pen += 1.0
    return e_pen, s_pen, {"energy_a": round(ea, 2), "energy_b": round(eb, 2), "step": round(step, 2),
                          "a_section": sa, "b_section": sb}


# ----------------------------------------------------------------- vocal bleed

def bleed(M, T, s0: float, s1: float) -> dict:
    """How much of T's own vocal is still inside its instrumental stems over [s0, s1] song seconds:
    the guest vocal rides on top of this. Vocal stem v vs instrumental stem x, both band-passed
    200-4000 Hz: g = <x,v>/<v,v> (in-phase leak), leak_db = level of g*v relative to x; plus the
    mid-band level of `other` inside T's sung frames vs its unsung frames (a melody also lifts it,
    so read it as an upper bound)."""
    from scipy.signal import butter, sosfiltfilt
    sos = butter(4, [200, 4000], "bp", fs=M.SR, output="sos")
    v = sosfiltfilt(sos, M._load(T.stems["vocals"], s0, s1).mean(0))
    res: Dict[str, float] = {}
    for st in ("other", "drums", "bass"):
        x = sosfiltfilt(sos, M._load(T.stems[st], s0, s1).mean(0))
        g = float(np.dot(x, v) / (np.dot(v, v) + 1e-12))
        res[f"{st}_leak_db"] = round(20 * np.log10(abs(g) * (np.std(v) + 1e-9) / (np.std(x) + 1e-9) + 1e-9), 1)
    x = sosfiltfilt(sos, M._load(T.stems["other"], s0, s1).mean(0))
    hop = int(0.05 * M.SR)
    m = len(x) // hop
    rms = np.sqrt(np.mean(x[: m * hop].reshape(m, hop) ** 2, axis=1) + 1e-12)
    t = s0 + (np.arange(m) + 0.5) * 0.05
    sung = np.array([any(sp["t"] <= tt <= sp["end"] for sp in T.spans) for tt in t])
    if sung.any() and (~sung).any():
        res["other_sung_vs_unsung_db"] = round(float(20 * np.log10(np.median(rms[sung]) / np.median(rms[~sung]))), 1)
    return res


# ----------------------------------------------------------------- audition

def _recipe_score(matcher, ta, tb, recipe: str, a_s: float, b_s: float) -> Optional[float]:
    """Cookbook score (CLAUDE.md s2 matcher) at the planned switch times. score_pair without the 8-bar
    snap (resolve_candidate snaps a user time to the 8-bar grid, up to 6 s away) so the score belongs
    to the moment that is actually played."""
    for cand in (recipe, recipe.split(" (")[0]):
        try:
            return float(matcher.score_pair(cand, ta, a_s, tb, b_s, snap_to_phrase=False).score)
        except Exception:
            continue
    return None


def _audition(M, A, B, mv: dict, n: dict, work: Path, tag: str, log) -> dict:
    """A 20 s -> B 20 s snippet through the real renderer, mastered, QA'd."""
    ref = n["a_swap_song_s"]
    mv = dict(mv, **({"over_bars": n["over_bars_eff"]} if "over_bars_eff" in n else {}))   # B's own out capped it
    pre = SNIP_S + mv.get("blend_bars", 8) * A.bar
    Ac = dataclasses.replace(A, t_in=max(0.0, ref - pre), t_out=A.t_out if A.t_out is not None else ref)
    Bc = dataclasses.replace(B, t_in=mv.get("b_target", n["b_swap_song_s"]), t_out=None)
    mv2 = {k: v for k, v in mv.items() if k != "b_target"}
    # B must outlast the key-locked window + its 32-beat ramp back to native, or the snippet ends mid-ramp
    lock = (max(mv.get("blend_bars", 8) / 2, mv.get("over_bars", 0)) * A.bar + M.RAMP_BEATS * B.beat
            if mv["kind"] in M.BLEND_KINDS else 0.0)
    clips, notes = M.plan([Ac, Bc], 8, 4, "cut", moves=[mv2], tail_s=SNIP_S + lock)
    mix, ov = M.render(clips, lambda m: None)
    out = work / f"snip_{tag}.mp3"
    rep = M.master(mix, out)
    plan = {"tracks": [{"name": t.name, "path": str(t.path), "bpm": round(t.bpm, 2)} for t in (Ac, Bc)],
            "transitions": notes} | ov
    pj = out.with_suffix(".plan.json")
    import json
    pj.write_text(json.dumps(plan, ensure_ascii=False))
    qa = M.run_qa(Path(rep["lossless"]), pj, out.with_suffix(".qa.png"))
    fails = M.qa_fails(qa)
    t0 = (qa.get("transitions") or [{}])[0]
    return {"fails": fails, "bump": t0.get("loudness_bump_lu", 0.0), "dip": t0.get("loudness_dip_lu", 0.0),
            "phase_ms": (t0.get("beat", {}).get("phase", {}) or {}).get("phase_err_ms"),
            "snippet": str(out), "swap_in_snippet_s": notes[0]["swap_out_s"]}


def choose(M, tracks: list, k: int, prior: List[dict], log, work: Path, bb: int = 8, brb: int = 4,
           want: str = "auto") -> Tuple[dict, dict]:
    from app.music_brain.agent_bridge import _get_knowledge
    from app.music_brain.analysis.analyzer import analyze
    from app.music_brain.matching.recipe_matcher import RecipeMatcher
    A, B = tracks[k], tracks[k + 1]
    a_t, b_t = A.t_out, B.t_in
    work.mkdir(parents=True, exist_ok=True)
    matcher = RecipeMatcher(_get_knowledge())
    ta, tb = analyze(str(A.path)), analyze(str(B.path))
    items, skipped = menu(M, A, B, a_t, b_t, want)
    items = [(r, m) for r, m in items if not any(r.startswith(b) for b in BANNED)]
    cands, rejected = [], [dict(s, kind="n/a") for s in skipped]
    for recipe, mv in items:
        moves = list(prior) + [mv] + [None] * (len(tracks) - 2 - k)
        try:
            _, notes = M.plan(tracks, bb, brb, "cut", moves=moves)
        except ValueError as e:
            rejected.append({"recipe": recipe, "kind": mv["kind"], "why": f"plan infeasible: {e}"})
            continue
        n = notes[k]
        why = gate(M, A, B, mv, n, a_t, b_t)
        if why:
            rejected.append({"recipe": recipe, "kind": mv["kind"], "why": why})
            continue
        e_pen, s_pen, nums = flow_costs(M, A, B, mv["kind"], n)
        rs = _recipe_score(matcher, ta, tb, recipe, n["a_swap_song_s"], n["b_swap_song_s"])
        cands.append({"recipe": recipe, "kind": mv["kind"], "move": mv, "note": n, "recipe_score": rs,
                      "energy_pen": round(e_pen, 2), "section_pen": round(s_pen, 2), "flow": nums,
                      "pre": (60 - (rs if rs is not None else 50)) / 20 + 4 * e_pen + 2 * s_pen})
    mash = sorted([c for c in cands if c["kind"] in MASH_KINDS],
                  key=lambda c: (-c["note"].get("over_vocal_bars", 0), c["pre"]))
    # one mashup per direction and length family is enough: keep the longest of each direction, then the rest
    seen, keep_mash = set(), []
    for c in mash:
        sig = (c["kind"], c["note"].get("over_vocal_bars"), c["note"]["b_swap_song_s"])
        if sig in seen:   # the over_bars cap collapses several menu lengths onto one render
            continue
        seen.add(sig)
        keep_mash.append(c)
    keep_mash = keep_mash[:TOP_MASH]
    others = sorted([c for c in cands if c["kind"] not in MASH_KINDS], key=lambda c: c["pre"])
    per_kind: Dict[str, int] = {}
    keep_other = []
    for c in others:
        if per_kind.get(c["kind"], 0) < 2 and len(keep_other) < MAX_AUDITION:
            per_kind[c["kind"]] = per_kind.get(c["kind"], 0) + 1
            keep_other.append(c)

    def run(c: dict, tag: str) -> None:
        try:
            c.update(_audition(M, A, B, c["move"], c["note"], work, f"p{k}_{tag}", log))
        except Exception as e:   # a candidate that cannot render is a rejected candidate
            c["fails"], c["error"] = [f"render error: {type(e).__name__}: {e}"], str(e)
        qa_pen = 100 * len(c["fails"]) + 2 * max(0.0, c.get("bump", 0.0) - 1.5) + 0.05 * abs(c.get("phase_ms") or 0.0)
        c["cost"] = round(qa_pen + c["pre"], 2)
        log(f"pair {k} {c['recipe']:<48} fails {len(c['fails'])} bump {c.get('bump', 0):+.1f} "
            f"phase {c.get('phase_ms')} energy_pen {c['energy_pen']} cost {c['cost']}")

    for i, c in enumerate(keep_mash):
        run(c, f"m{i}")
        if c["kind"] in MASH_KINDS and not c["fails"]:
            n = c["note"]
            try:   # the guest vocal sits over THIS track's instrumental: report its own vocal leak there
                T, a_s = (B, n["b_swap_song_s"]) if c["kind"] == "overlay" else (A, n["a_swap_song_s"])
                dur = (n["over_vocal_bars"]) * T.bar
                s0 = a_s if c["kind"] == "overlay" else a_s - dur
                c["bleed"] = bleed(M, T, max(0.0, s0), s0 + dur)
            except Exception as e:
                c["bleed"] = {"error": str(e)}
    clean_mash = [c for c in keep_mash if not c["fails"]]
    pool = clean_mash
    if not clean_mash:   # mashup failed / not available: audition the fallbacks
        for i, c in enumerate(keep_other):
            run(c, f"f{i}")
        pool = [c for c in keep_other if "cost" in c] or [c for c in keep_mash if "cost" in c]
    if not pool:
        raise ValueError(f"pair {k}: no feasible move ({len(rejected)} rejected: {[r['why'] for r in rejected][:4]})")
    best = min(pool, key=lambda c: c["cost"])

    def row(c: dict) -> dict:
        return {k2: c.get(k2) for k2 in ("recipe", "kind", "recipe_score", "cost", "fails", "bump", "dip", "phase_ms",
                                         "energy_pen", "section_pen", "flow", "bleed", "snippet")
                } | {"over_vocal_bars": c["note"].get("over_vocal_bars")}
    why_parts = [f"{best['recipe']}", f"recipe score {best['recipe_score'] and round(best['recipe_score'], 1)}",
                 f"QA fails {len(best['fails'])}", f"bump {best.get('bump', 0):+.1f} LU",
                 f"energy {best['flow']['energy_a']}->{best['flow']['energy_b']}",
                 f"{best['flow']['a_section']}->{best['flow']['b_section']}"]
    if best.get("over_vocal_bars"):
        why_parts.append(f"guest vocal {best['note']['over_vocal_bars']} bars over the beat")
    if best["kind"] in MASH_KINDS:
        why_parts.append("mashup default: gates passed + QA clean")
    elif keep_mash:
        why_parts.append("mashup tried first, QA failed: " + "; ".join(f"{c['recipe']}: {c['fails']}" for c in keep_mash))
    elif any(s["recipe"].startswith("Acapella") for s in skipped):
        why_parts.append("no mashup: " + next(s["why"] for s in skipped if s["recipe"].startswith("Acapella")))
    fb = None
    if best["kind"] in MASH_KINDS and keep_other:   # audited fallback for a full-mix QA failure of the mashup
        f0 = min(keep_other, key=lambda c: c["pre"])
        if "cost" not in f0:
            run(f0, "fb")
        if not f0["fails"]:
            fb = {"move": f0["move"], "report": {"move": f0["kind"], "recipe": f0["recipe"],
                                                 "why": f"fallback for the mashup: {f0['recipe']}, snippet QA clean",
                                                 "candidates": [], "rejected": rejected}}
    report = {"move": best["kind"], "recipe": best["recipe"], "why": ", ".join(why_parts),
              "candidates": [row(c) for c in keep_mash + keep_other if c is not best and "cost" in c],
              "rejected": rejected}
    if fb:
        report["fallback"] = fb
    if best.get("bleed"):
        report["bleed"] = best["bleed"]
    return best["move"], report
