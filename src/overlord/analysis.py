"""Measuring mixes: loudness (ITU-R BS.1770-4 / EBU R128), peaks, tone, stereo, dynamics.

Every function takes float audio shaped (samples, channels) and returns plain
dicts of rounded numbers, so results go straight back to the model as JSON.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from scipy import signal

from .audio_io import AUDIO_EXTENSIONS, read_audio

NEG_INF = -144.0

BANDS: list[tuple[str, float, float]] = [
    ("sub", 20, 60),
    ("bass", 60, 200),
    ("low_mids", 200, 500),
    ("mids", 500, 2000),
    ("upper_mids", 2000, 4000),
    ("presence", 4000, 8000),
    ("air", 8000, 20000),
]

BAND_HINTS = {
    "sub": "kick and bass fundamentals, rumble",
    "bass": "bass guitar, kick body, low guitar chug",
    "low_mids": "mud and boxiness: guitars, bass, room, toms",
    "mids": "guitar and vocal body, snare",
    "upper_mids": "bite and harshness: guitar fizz, vocal edge, cymbals",
    "presence": "clarity and attack, sibilance",
    "air": "cymbals, sheen, hiss",
}

THIRD_OCTAVES = [1000 * 2 ** (n / 3) for n in range(-16, 14)]  # 25 Hz .. 20 kHz


def db(x: float) -> float:
    return 10 * math.log10(x) if x > 0 else NEG_INF


def amp_db(x: float) -> float:
    return 20 * math.log10(x) if x > 0 else NEG_INF


def r(x: float, n: int = 1):
    if x is None or not math.isfinite(x) or x <= NEG_INF:
        return None
    return round(float(x), n)


# --------------------------------------------------------------- loudness
def _k_weighting(rate: int):
    """BS.1770 pre-filter + RLB high-pass, derived for any sample rate."""
    g, q, fc = 3.999843853973347, 0.7071752369554196, 1681.974450955533
    k = math.tan(math.pi * fc / rate)
    vh = 10 ** (g / 20)
    vb = vh ** 0.4996667741545416
    a0 = 1 + k / q + k * k
    b1 = [(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0]
    a1 = [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    fc2, q2 = 38.13547087602444, 0.5003270373238773
    k2 = math.tan(math.pi * fc2 / rate)
    d = 1 + k2 / q2 + k2 * k2
    b2 = [1.0, -2.0, 1.0]
    a2 = [1.0, 2 * (k2 * k2 - 1) / d, (1 - k2 / q2 + k2 * k2) / d]
    return (b1, a1), (b2, a2)


def _channel_weights(n: int) -> np.ndarray:
    w = np.ones(n)
    if n == 6:  # L R C LFE Ls Rs
        w = np.array([1, 1, 1, 0, 1.41, 1.41])
    return w


def _block_powers(audio: np.ndarray, rate: int, window_s: float, hop_s: float = 0.1) -> np.ndarray:
    (b1, a1), (b2, a2) = _k_weighting(rate)
    z = signal.lfilter(b2, a2, signal.lfilter(b1, a1, audio.astype(np.float64), axis=0), axis=0)
    weighted = (z * z) @ _channel_weights(audio.shape[1])
    win, hop = int(round(window_s * rate)), int(round(hop_s * rate))
    if len(weighted) < win:
        return np.array([weighted.mean()]) if len(weighted) else np.array([0.0])
    cs = np.concatenate([[0.0], np.cumsum(weighted)])
    starts = np.arange(0, len(weighted) - win + 1, hop)
    return (cs[starts + win] - cs[starts]) / win


def _to_lufs(power):
    return -0.691 + 10 * np.log10(np.maximum(power, 1e-20))


def loudness(audio: np.ndarray, rate: int) -> dict:
    m_pow = _block_powers(audio, rate, 0.4)
    m = _to_lufs(m_pow)
    gated = m_pow[m > -70]
    integrated = NEG_INF
    if len(gated):
        rel = _to_lufs(gated.mean()) - 10
        final = m_pow[(m > -70) & (m > rel)]
        if len(final):
            integrated = float(_to_lufs(final.mean()))
    s_pow = _block_powers(audio, rate, 3.0)
    s = _to_lufs(s_pow)
    lra = None
    s_abs = s_pow[s > -70]
    if len(s_abs) > 1:
        rel = _to_lufs(s_abs.mean()) - 20
        vals = s[(s > -70) & (s > rel)]
        if len(vals) > 1:
            lra = float(np.percentile(vals, 95) - np.percentile(vals, 10))
    return {
        "integrated_lufs": r(integrated),
        "short_term_max_lufs": r(float(s.max())) if len(s) else None,
        "momentary_max_lufs": r(float(m.max())) if len(m) else None,
        "loudness_range_lu": r(lra),
        "_short_term_series": s,
    }


# ------------------------------------------------------------------ peaks
def true_peak(audio: np.ndarray, chunk_s: float = 5.0, rate: int = 48000) -> float:
    """4x-oversampled peak (BS.1770 true-peak approximation), in linear units."""
    peak = 0.0
    chunk, pad = int(chunk_s * rate), 64
    for c in range(audio.shape[1]):
        x = audio[:, c].astype(np.float64)
        for start in range(0, len(x), chunk):
            seg = x[max(0, start - pad):start + chunk + pad]
            if len(seg) < 4:
                continue
            up = signal.resample_poly(seg, 4, 1)
            peak = max(peak, float(np.abs(up).max()))
    return peak


def clipping_runs(audio: np.ndarray, threshold: float = 0.9999, min_run: int = 3) -> int:
    over = (np.abs(audio) >= threshold).any(axis=1).astype(np.int8)
    if not over.any():
        return 0
    edges = np.diff(np.concatenate([[0], over, [0]]))
    starts, ends = np.where(edges == 1)[0], np.where(edges == -1)[0]
    return int(((ends - starts) >= min_run).sum())


# --------------------------------------------------------------- spectrum
def _psd(x: np.ndarray, rate: int):
    nper = 8192 if len(x) >= 8192 else max(256, 2 ** int(math.log2(max(len(x), 256))))
    return signal.welch(x, fs=rate, nperseg=nper, window="hann", average="mean")


def _band_power(freqs, psd, lo, hi) -> float:
    sel = (freqs >= lo) & (freqs < hi)
    return float(psd[sel].sum()) if sel.any() else 0.0


def spectrum(audio: np.ndarray, rate: int) -> dict:
    mono = audio.mean(axis=1)
    f, p = _psd(mono, rate)
    total = float(p[(f >= 20) & (f < 20000)].sum()) or 1e-20
    bands = {name: _band_power(f, p, lo, min(hi, rate / 2)) for name, lo, hi in BANDS}
    thirds = {}
    for fc in THIRD_OCTAVES:
        if fc * 2 ** (1 / 6) > rate / 2:
            break
        thirds[fc] = _band_power(f, p, fc * 2 ** (-1 / 6), fc * 2 ** (1 / 6))
    return {
        "band_share_db": {k: r(db(v / total)) for k, v in bands.items()},
        "band_level_db": {k: db(v) for k, v in bands.items()},
        "third_octave_share_db": {round(fc): db(v / total) for fc, v in thirds.items()},
        "spectral_centroid_hz": r(float((f * p).sum() / max(p.sum(), 1e-20)), 0),
    }


# ----------------------------------------------------------------- stereo
def stereo(audio: np.ndarray, rate: int) -> dict:
    if audio.shape[1] < 2:
        return {"channels": 1}
    left, right = audio[:, 0].astype(np.float64), audio[:, 1].astype(np.float64)
    denom = math.sqrt(float((left * left).sum()) * float((right * right).sum()))
    corr = float((left * right).sum() / denom) if denom > 0 else 1.0
    mid, side = (left + right) / 2, (left - right) / 2
    f, pm = _psd(mid, rate)
    _, ps = _psd(side, rate)
    out = {
        "correlation": r(corr, 2),
        "side_to_mid_db": r(db(float(ps.sum()) / max(float(pm.sum()), 1e-20))),
        "low_end_side_to_mid_db": r(db(_band_power(f, ps, 20, 150) / max(_band_power(f, pm, 20, 150), 1e-20))),
        "balance_db_left_minus_right": r(db(float((left ** 2).mean()) / max(float((right ** 2).mean()), 1e-20)), 2),
        "band_width_db": {name: r(db(_band_power(f, ps, lo, hi) / max(_band_power(f, pm, lo, hi), 1e-20)))
                          for name, lo, hi in BANDS},
    }
    return out


# ------------------------------------------------------------- full report
def analyze(audio: np.ndarray, rate: int) -> dict:
    lo = loudness(audio, rate)
    s_series = lo.pop("_short_term_series")
    tp = true_peak(audio, rate=rate)
    sample_peak = float(np.abs(audio).max()) if audio.size else 0.0
    rms = math.sqrt(float((audio.astype(np.float64) ** 2).mean())) if audio.size else 0.0
    sp = spectrum(audio, rate)
    st = stereo(audio, rate)
    integrated = lo["integrated_lufs"]
    report = {
        "duration_s": r(len(audio) / rate, 2),
        "sample_rate": rate,
        "channels": int(audio.shape[1]),
        "loudness": lo,
        "peaks": {
            "true_peak_dbtp": r(amp_db(tp), 2),
            "sample_peak_dbfs": r(amp_db(sample_peak), 2),
            "clipped_runs": clipping_runs(audio),
            "dc_offset": [round(float(v), 5) for v in audio.mean(axis=0)],
        },
        "dynamics": {
            "peak_to_loudness_ratio_db": r(amp_db(tp) - integrated) if integrated is not None else None,
            "crest_factor_db": r(amp_db(sample_peak) - amp_db(rms)),
            "loudest_3s_minus_integrated_lu": r(float(s_series.max()) - integrated) if integrated is not None and len(s_series) else None,
        },
        "tone": {
            "band_share_db": sp["band_share_db"],
            "spectral_centroid_hz": sp["spectral_centroid_hz"],
        },
        "stereo": st,
    }
    report["notes"] = mix_notes(report)
    report["_spectrum"] = sp
    return report


def mix_notes(rep: dict) -> list[str]:
    notes = []
    lo, pk, dyn, st = rep["loudness"], rep["peaks"], rep["dynamics"], rep["stereo"]
    i = lo["integrated_lufs"]
    if i is None:
        return ["File is silent (or almost)."]
    if i > -7:
        notes.append(f"Very loud ({i} LUFS). Streaming services will turn this down a lot (Spotify/YouTube play around -14); loud masters lose punch for no gain.")
    elif i < -18:
        notes.append(f"Quiet for a finished master ({i} LUFS) - fine for a mix going to mastering.")
    tp = pk["true_peak_dbtp"]
    if tp is not None and tp > -1.0:
        notes.append(f"True peak {tp} dBTP is above -1: lossy encoding (MP3/AAC/Opus) may clip. Lower the limiter ceiling to -1 dBTP.")
    if pk["clipped_runs"]:
        notes.append(f"{pk['clipped_runs']} places where samples sit at full scale for 3+ samples (likely clipping).")
    if any(abs(v) > 0.002 for v in pk["dc_offset"]):
        notes.append("DC offset present - a high-pass around 20-30 Hz removes it.")
    plr = dyn["peak_to_loudness_ratio_db"]
    if plr is not None and plr < 7:
        notes.append(f"Heavily compressed/limited (peak-to-loudness {plr} dB). Under ~7 dB transients usually sound squashed.")
    if lo["loudness_range_lu"] is not None and lo["loudness_range_lu"] > 12:
        notes.append(f"Wide loudness range ({lo['loudness_range_lu']} LU) - quiet parts may get lost; consider riding levels or gentle bus compression.")
    if st.get("channels") != 1 and st.get("correlation") is not None:
        if st["correlation"] < 0:
            notes.append(f"Negative stereo correlation ({st['correlation']}): phase problem, parts will cancel in mono.")
        elif st["correlation"] < 0.2:
            notes.append(f"Very wide/uncorrelated stereo ({st['correlation']}); check it in mono.")
        if (st.get("low_end_side_to_mid_db") or NEG_INF) > -12:
            notes.append(f"Low end is wide (side/mid below 150 Hz: {st['low_end_side_to_mid_db']} dB). Keep kick/bass centered for punch and vinyl/club safety.")
        bal = st.get("balance_db_left_minus_right") or 0
        if abs(bal) > 1.0:
            notes.append(f"Mix leans {'left' if bal > 0 else 'right'} by {abs(bal)} dB.")
    return notes


def analyze_file(path: str | Path) -> dict:
    audio, rate = read_audio(path)
    rep = analyze(audio, rate)
    rep.pop("_spectrum")
    rep["file"] = str(Path(path).expanduser())
    return rep


# ------------------------------------------------------- reference compare
def compare(mix_path: str | Path, ref_path: str | Path) -> dict:
    mix_audio, mix_rate = read_audio(mix_path)
    ref_audio, ref_rate = read_audio(ref_path)
    mix, ref = analyze(mix_audio, mix_rate), analyze(ref_audio, ref_rate)
    ms, rs = mix.pop("_spectrum"), ref.pop("_spectrum")

    band_diff = {}
    for name, *_ in BANDS:
        a, b = ms["band_share_db"][name], rs["band_share_db"][name]
        band_diff[name] = r(a - b) if a is not None and b is not None else None

    third_diff = {}
    for fc, a in ms["third_octave_share_db"].items():
        b = rs["third_octave_share_db"].get(fc)
        if b is not None and a > NEG_INF and b > NEG_INF:
            third_diff[fc] = a - b
    # smooth over neighbours so single resonances don't dominate the summary
    keys = list(third_diff)
    smooth = {k: float(np.mean([third_diff[keys[j]] for j in range(max(0, i - 1), min(len(keys), i + 2))]))
              for i, k in enumerate(keys)}
    biggest = sorted(smooth.items(), key=lambda kv: -abs(kv[1]))[:5]

    def g(rep, *path):
        for p in path:
            rep = rep.get(p) if isinstance(rep, dict) else None
        return rep

    deltas = {
        "integrated_lufs": _delta(g(mix, "loudness", "integrated_lufs"), g(ref, "loudness", "integrated_lufs")),
        "true_peak_dbtp": _delta(g(mix, "peaks", "true_peak_dbtp"), g(ref, "peaks", "true_peak_dbtp")),
        "peak_to_loudness_ratio_db": _delta(g(mix, "dynamics", "peak_to_loudness_ratio_db"), g(ref, "dynamics", "peak_to_loudness_ratio_db")),
        "loudness_range_lu": _delta(g(mix, "loudness", "loudness_range_lu"), g(ref, "loudness", "loudness_range_lu")),
        "stereo_side_to_mid_db": _delta(g(mix, "stereo", "side_to_mid_db"), g(ref, "stereo", "side_to_mid_db")),
        "stereo_correlation": _delta(g(mix, "stereo", "correlation"), g(ref, "stereo", "correlation"), 2),
    }
    notes = []
    for name, d in band_diff.items():
        if d is not None and abs(d) >= 1.5:
            more = "more" if d > 0 else "less"
            notes.append(f"{name.replace('_', ' ')}: {abs(d)} dB {more} than the reference ({BAND_HINTS[name]}).")
    if deltas["integrated_lufs"] is not None and abs(deltas["integrated_lufs"]) >= 1:
        notes.append(f"Loudness differs by {deltas['integrated_lufs']} LU (tone comparison above is already loudness-matched).")
    d = deltas["peak_to_loudness_ratio_db"]
    if d is not None and abs(d) >= 2:
        notes.append(f"Mix is {'more dynamic' if d > 0 else 'more compressed'} than the reference by {abs(d)} dB peak-to-loudness.")
    d = deltas["stereo_side_to_mid_db"]
    if d is not None and abs(d) >= 2:
        notes.append(f"Mix is {'wider' if d > 0 else 'narrower'} than the reference ({abs(d)} dB side/mid).")
    return {
        "mix": str(Path(mix_path).expanduser()),
        "reference": str(Path(ref_path).expanduser()),
        "band_difference_db": band_diff,
        "largest_third_octave_differences_db": {f"{k} Hz": r(v) for k, v in biggest},
        "deltas_mix_minus_reference": deltas,
        "notes": notes,
        "mix_summary": {k: mix[k] for k in ("loudness", "peaks", "dynamics", "stereo")},
        "mix_notes": mix["notes"],
        "reference_summary": {k: ref[k] for k in ("loudness", "peaks", "dynamics")},
    }


def _delta(a, b, n=1):
    return round(a - b, n) if a is not None and b is not None else None


# --------------------------------------------------------------------- stems
def analyze_stems(folder: str | Path) -> dict:
    folder = Path(folder).expanduser()
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in AUDIO_EXTENSIONS and not p.name.startswith("."))
    if not files:
        raise FileNotFoundError(f"no audio files in {folder}")
    stems, lengths, rates = {}, set(), set()
    mix_sum = None
    for p in files:
        audio, rate = read_audio(p)
        rates.add(rate)
        lengths.add(len(audio))
        lo = loudness(audio, rate)
        lo.pop("_short_term_series")
        sp = spectrum(audio, rate)
        stems[p.stem] = {
            "integrated_lufs": lo["integrated_lufs"],
            "true_peak_dbtp": r(amp_db(true_peak(audio, rate=rate)), 2),
            "band_level_db": sp["band_level_db"],
            "home_band": max(sp["band_share_db"], key=lambda k: sp["band_share_db"][k] or NEG_INF),
        }
        st = audio if audio.shape[1] == 2 else np.repeat(audio[:, :1], 2, axis=1)
        if mix_sum is None:
            mix_sum = st.astype(np.float64).copy()
            mix_rate = rate
        elif rate == mix_rate:
            n = max(len(mix_sum), len(st))
            if len(mix_sum) < n:
                mix_sum = np.pad(mix_sum, ((0, n - len(mix_sum)), (0, 0)))
            mix_sum[:len(st)] += st

    # masking: in each band, which stems are close to each other at the top
    masking = []
    for name, *_ in BANDS:
        levels = sorted(((s, d["band_level_db"][name]) for s, d in stems.items()), key=lambda kv: -kv[1])
        if len(levels) < 2 or levels[0][1] <= NEG_INF:
            continue
        top = levels[0][1]
        crowd = [s for s, lv in levels if lv >= top - 4]
        if len(crowd) >= 2:
            masking.append({"band": name, "competing_stems": crowd[:4], "hint": BAND_HINTS[name]})

    total_lufs = None
    if mix_sum is not None:
        total_lufs = loudness(mix_sum.astype(np.float32), mix_rate)["integrated_lufs"]
    out_stems = {}
    for s, d in stems.items():
        rel = _delta(d["integrated_lufs"], total_lufs) if total_lufs is not None else None
        out_stems[s] = {
            "integrated_lufs": d["integrated_lufs"],
            "relative_to_sum_lu": rel,
            "true_peak_dbtp": d["true_peak_dbtp"],
            "home_band": d["home_band"],
            "band_level_db": {k: r(v) for k, v in d["band_level_db"].items()},
        }
    notes = []
    if len(rates) > 1:
        notes.append(f"Stems have different sample rates: {sorted(rates)}.")
    if len(lengths) > 1:
        notes.append("Stems have different lengths - make sure they were all exported from the same start point.")
    hot = [s for s, d in out_stems.items() if d["true_peak_dbtp"] is not None and d["true_peak_dbtp"] > -0.5]
    if hot:
        notes.append(f"Stems peaking near or over 0 dBFS: {hot}.")
    return {
        "folder": str(folder),
        "summed_lufs": total_lufs,
        "stems": out_stems,
        "frequency_competition": masking,
        "notes": notes,
    }
