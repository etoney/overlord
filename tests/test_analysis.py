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


def _wav(path, seconds, rate=1000):
    import struct
    data = b"\0\0" * int(seconds * rate)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    path.write_bytes(b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE" + b"fmt " + struct.pack("<I", 16) + fmt
                     + b"data" + struct.pack("<I", len(data)) + data)


def test_export_finds_a_bounce_saved_elsewhere(tmp_path, monkeypatch):
    """Studio Pro exports to the folder set in its own export settings: Overlord finds the file,
    uses it where it is, and remembers that folder."""
    import threading, time as _t
    from overlord import config, export, studio_app
    settings = {}
    monkeypatch.setattr(config, "load_settings", lambda: dict(settings))
    monkeypatch.setattr(config, "save_settings", lambda s: (settings.clear(), settings.update(s)))
    bounces = tmp_path / "Overlord" / "Bounces"; bounces.mkdir(parents=True)
    exports = tmp_path / "Documents" / "Studio Pro" / "Exports"; exports.mkdir(parents=True)
    monkeypatch.setattr(config, "bounce_dir", lambda: bounces)
    monkeypatch.setattr(export, "_search_roots", lambda: [tmp_path / "Documents"])
    monkeypatch.setattr(export.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    monkeypatch.setattr(export, "_session_name", lambda: "Some Session")
    clicks = []
    monkeypatch.setattr(studio_app, "click_menu", lambda path: path)
    monkeypatch.setattr(studio_app, "key", lambda k: k)
    monkeypatch.setattr(studio_app, "answer_clipping_warning", lambda: clicks.append(1) or None)

    def render():
        _t.sleep(1.0)
        _wav(exports / "Before.wav", 30)
    threading.Thread(target=render).start()
    out = export.export("mixdown", timeout=60, settle=0.5)
    assert out["files"] == [str(exports / "Before.wav")] and (exports / "Before.wav").exists()
    assert settings["studio_export_dir"] == str(exports)
    assert any("used the file there" in n for n in out["notes"])
    assert clicks  # it looked for the clipping question while waiting
    assert export.list_bounces()[0]["path"] == str(exports / "Before.wav")


def test_clipping_warning_is_answered(monkeypatch):
    from overlord import studio_app
    clicked = []
    monkeypatch.setattr(studio_app, "dialogs", lambda: [
        {"window": 1, "container": 1, "text": "Studio Pro - New Song", "buttons": []},
        {"window": 2, "container": 1, "text": "Clipping occurred during export. Do you want to export anyway?",
         "buttons": ["Cancel", "Export"]}])
    monkeypatch.setattr(studio_app, "click_button", lambda w, c, b: clicked.append((w, c, b)))
    assert "Export" in studio_app.answer_clipping_warning()
    assert clicked == [(2, 1, "Export")]
    # Studio Pro 8's real wording: answering Yes would DELETE the bounce. It must answer No.
    monkeypatch.setattr(studio_app, "dialogs", lambda: [
        {"window": 1, "container": 1, "text": "The following issues occurred during export: Before.wav: "
         "Clipping has occurred. Do you want to delete the exported file?", "buttons": ["Yes", "No"]}])
    clicked.clear()
    assert "kept it" in studio_app.answer_clipping_warning()
    assert clicked == [(1, 1, "No")]
    monkeypatch.setattr(studio_app, "dialogs", lambda: [
        {"window": 2, "container": 1, "text": "Save changes to New Song?", "buttons": ["Cancel", "Don't Save", "Save"]}])
    clicked.clear()
    assert studio_app.answer_clipping_warning() is None and not clicked


def test_export_search_leaves_song_media_alone(tmp_path, monkeypatch):
    from overlord import config, export
    import time as _t
    monkeypatch.setattr(config, "load_settings", lambda: {})
    bounces = tmp_path / "Bounces"; bounces.mkdir()
    song = tmp_path / "Documents" / "New Song"
    media = song / "Media"; media.mkdir(parents=True)
    mix = song / "Mixdown"; mix.mkdir()
    other = tmp_path / "Documents" / "Exports"; other.mkdir()
    monkeypatch.setattr(config, "bounce_dir", lambda: bounces)
    monkeypatch.setattr(export, "_search_roots", lambda: [tmp_path / "Documents"])
    monkeypatch.setattr(export.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    started = _t.time()
    _wav(media / "Guitar Freeze.wav", 60)          # a song's own audio: never
    (mix / "Take.wav").write_bytes(b"x")           # a Mixdown folder: yes
    _wav(other / "Before.wav", 60)                 # a long new WAV elsewhere: yes
    _wav(other / "blip.wav", 2)                    # a short sound: no
    found = export._find_elsewhere(started, bounces, "New Song")
    assert sorted(p.name for p in found) == ["Before.wav", "Take.wav"]


def test_bounce_found_in_the_open_songs_folder_on_any_drive(tmp_path, monkeypatch):
    """The song lives on an external drive: its Mixdown folder is found from the song file's path,
    and it isn't remembered as a fixed export folder (it changes with every song)."""
    import time as _t
    from overlord import config, export, studio_app
    settings = {}
    monkeypatch.setattr(config, "load_settings", lambda: dict(settings))
    monkeypatch.setattr(config, "save_settings", lambda s: (settings.clear(), settings.update(s)))
    bounces = tmp_path / "Overlord" / "Bounces"; bounces.mkdir(parents=True)
    song = tmp_path / "Volumes" / "Castle Danger Music" / "Songs" / "The Apprehended (Praxctive Mix)"
    (song / "Media").mkdir(parents=True); (song / "Mixdown").mkdir()
    monkeypatch.setattr(config, "bounce_dir", lambda: bounces)
    monkeypatch.setattr(export, "_search_roots", lambda: [])
    monkeypatch.setattr(export.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(OSError()))
    started = _t.time()
    _wav(song / "Media" / "Gtr L.wav", 60)                     # the song's own audio: never
    _wav(song / "Mixdown" / "Mix 3.wav", 5)                    # short, unnamed, but in the song's folder: yes
    found = export._find_elsewhere(started, bounces, "Some Other Name", song)
    assert [p.name for p in found] == ["Mix 3.wav"]

    monkeypatch.setattr(studio_app, "song_path", lambda: song / "The Apprehended (Praxctive Mix).song")
    assert export.song_dir() == song
    assert export.latest_bounce() == song / "Mixdown" / "Mix 3.wav"


def test_a_bounce_of_only_part_of_the_song_is_caught(tmp_path):
    from overlord import export
    song = tmp_path / "Song"; (song / "Media").mkdir(parents=True)
    _wav(song / "Media" / "Kick.wav", 200)
    _wav(song / "Media" / "Vox.wav", 180)
    assert round(export.song_audio_seconds(song)) == 200
    assert "loop or a selection" in export.short_bounce_warning(42, 200)
    assert export.short_bounce_warning(190, 200) is None      # the whole song (takes start a little early)
    assert export.short_bounce_warning(20, 30) is None        # a short song: too close to call
    assert export.song_audio_seconds(tmp_path / "nowhere") is None
