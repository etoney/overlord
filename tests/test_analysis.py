import numpy as np
import pytest

from overlord import analysis as A
from overlord.audio_io import read_audio, write_wav

FS = 48000


def sine(freq, db, seconds, fs=FS, channels=2):
    t = np.arange(int(fs * seconds)) / fs
    x = 10 ** (db / 20) * np.sin(2 * np.pi * freq * t)
    return np.stack([x] * channels, axis=1).astype(np.float32)


def test_ebu_1khz_reference():
    assert A.loudness(sine(1000, -23, 20), FS)["integrated_lufs"] == pytest.approx(-23.0, abs=0.1)
    assert A.loudness(sine(1000, -23, 20, fs=44100), 44100)["integrated_lufs"] == pytest.approx(-23.0, abs=0.1)


def test_gating_and_lra():
    gated = np.concatenate([sine(1000, -36, 10), sine(1000, -23, 60), sine(1000, -36, 10)])
    assert A.loudness(gated, FS)["integrated_lufs"] == pytest.approx(-23.0, abs=0.1)
    lra = np.concatenate([sine(1000, -20, 20), sine(1000, -30, 20)])
    assert A.loudness(lra, FS)["loudness_range_lu"] == pytest.approx(10, abs=1)


def test_true_peak_catches_intersample():
    x = np.sin(2 * np.pi * (FS / 4) * np.arange(FS) / FS + np.pi / 4)[:, None].astype(np.float32)
    assert A.amp_db(float(np.abs(x).max())) == pytest.approx(-3.0, abs=0.05)
    assert A.amp_db(A.true_peak(x, rate=FS)) == pytest.approx(0.0, abs=0.3)


def test_clipping_detection():
    x = sine(100, 3, 1)  # +3 dB sine, clipped
    x = np.clip(x, -1, 1)
    assert A.clipping_runs(x) > 10


def test_wav_roundtrip_and_report(tmp_path):
    x = sine(120, -12, 3)
    p = tmp_path / "a.wav"
    write_wav(p, x, FS)
    y, fs = read_audio(p)
    assert fs == FS and y.shape == x.shape and np.allclose(x, y, atol=1e-6)
    rep = A.analyze_file(p)
    assert rep["tone"]["band_share_db"]["bass"] == pytest.approx(0, abs=0.5)  # all energy at 120 Hz
    assert rep["stereo"]["correlation"] == 1.0


def test_compare_finds_extra_low_mids(tmp_path):
    rng = np.random.default_rng(1)
    noise = rng.normal(0, 0.05, (FS * 10, 2)).astype(np.float32)
    write_wav(tmp_path / "ref.wav", noise, FS)
    bump = sine(300, -20, 10)
    write_wav(tmp_path / "mix.wav", noise + bump, FS)
    res = A.compare(tmp_path / "mix.wav", tmp_path / "ref.wav")
    assert res["band_difference_db"]["low_mids"] > 3
    assert any("low mids" in n for n in res["notes"])


def test_stems_competition(tmp_path):
    folder = tmp_path / "stems"
    folder.mkdir()
    write_wav(folder / "bass.wav", sine(80, -12, 5), FS)
    write_wav(folder / "guitar.wav", sine(90, -13, 5) + sine(1500, -20, 5), FS)
    write_wav(folder / "vocal.wav", sine(1000, -14, 5), FS)
    res = A.analyze_stems(folder)
    assert set(res["stems"]) == {"bass", "guitar", "vocal"}
    bass_band = [m for m in res["frequency_competition"] if m["band"] == "bass"]
    assert bass_band and set(bass_band[0]["competing_stems"]) == {"bass", "guitar"}


def test_previous_bounce_is_renamed_not_overwritten(tmp_path):
    from overlord.export import protect_previous
    old = tmp_path / "Legal Homicide.wav"
    old.write_bytes(b"first bounce")
    (tmp_path / "Legal Homicide(2).wav").write_bytes(b"second")
    kept = protect_previous(tmp_path, "Legal Homicide")
    assert len(kept) == 1 and not old.exists()
    assert (tmp_path / kept[0]).read_bytes() == b"first bounce"
    assert (tmp_path / "Legal Homicide(2).wav").exists()
    assert protect_previous(tmp_path, None) == []
