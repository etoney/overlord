import pytest

from fake_host import FakeStudio
from overlord.mixer import Mixer

# 20 channels, like a real session: 5 rhythm guitars share a short name, buses at the end,
# and Studio Pro's last bank shifts by only 4
TRACKS = ["01_Kick", "02_Snare", "03_Tom1", "Rhythm GTR C 2", "Rhythm GTR L 2", "Rhythm GTR L 3",
          "Rhythm GTR R 2", "Rhythm GTR R 3", "25_LeadVox", "26_LeadVoxDT1", "13_Bass DI", "12_Bass Amp",
          "Lead GTR L 1", "Lead GTR R 2", "15_Synth", "11_SFX", "DrumBus", "GtrBs", "LdVxBs", "BassBus"]


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERLORD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OVERLORD_BOUNCE_DIR", str(tmp_path / "bounces"))


def studio(**kw):
    s = FakeStudio(TRACKS, lcd_delay=0.02, last_bank_fills=True, **kw)
    s.refresh()
    return s, Mixer(s.surface)


def db(m, s, i):
    return m.pos_to_db(s.faders[i])


def test_balance_moves_the_right_faders_once():
    s, m = studio()
    start = {i: db(m, s, i) for i in range(len(TRACKS))}
    rhythm = [{"track": t, "fader_change_db": -4.0} for t in TRACKS if t.startswith("Rhythm")]
    moves = rhythm + [{"track": "25_LeadVox", "fader_change_db": 3.0}, {"track": "26_LeadVoxDT1", "fader_change_db": 3.0},
                      {"track": "02_Snare", "fader_change_db": 2.0}, {"track": "15_Synth", "fader_change_db": -2.5}]
    out = m.apply_balance(moves, settle=0.05)
    assert not out["skipped"], out["skipped"]
    assert sorted(out["moved"]) == sorted(mv["track"] for mv in moves)
    want = {TRACKS.index(mv["track"]): mv["fader_change_db"] for mv in moves}
    for i in range(len(TRACKS)):
        assert db(m, s, i) == pytest.approx(start[i] + want.get(i, 0.0), abs=0.35), TRACKS[i]   # buses untouched, nothing twice


def test_balance_leaves_ambiguous_and_automated_faders_to_trim():
    s, m = studio(automated={TRACKS.index("15_Synth")})
    moves = [{"track": "Rhythm GTR C 2", "fader_change_db": -4.0}, {"track": "Rhythm GTR L 2", "fader_change_db": -2.0},
             {"track": "15_Synth", "fader_change_db": -3.0}, {"track": "Nowhere Track", "fader_change_db": 2.0}]
    before = dict(s.faders)
    out = m.apply_balance(moves, settle=0.15)
    why = {sk["track"]: sk["why"] for sk in out["skipped"]}
    assert out["moved"] == []
    assert "matches 5 channels" in why["Rhythm GTR C 2"] and "won't stay" in why["15_Synth"] and "not on the control surface" in why["Nowhere Track"]
    assert s.faders == before


def test_balance_prefers_the_more_specific_short_name():
    # Studio Pro shortens "Lead GTR R" to LdGTRR and "Lead GTR R 2" to LdGTRR2
    s = FakeStudio(["LdGTRR", "LdGTRR2", "01_Kick"], lcd_delay=0.02)
    s.refresh()
    m = Mixer(s.surface)
    before = [m.pos_to_db(s.faders[i]) for i in range(3)]
    out = m.apply_balance([{"track": "Lead GTR R", "fader_change_db": 2.0}, {"track": "Lead GTR R 2", "fader_change_db": 4.0}], settle=0.05)
    assert not out["skipped"], out["skipped"]
    assert m.pos_to_db(s.faders[0]) == pytest.approx(before[0] + 2.0, abs=0.35)
    assert m.pos_to_db(s.faders[1]) == pytest.approx(before[1] + 4.0, abs=0.35)


def test_balance_stops_when_several_tracks_are_selected():
    # Studio Pro moves every selected track's fader together: one -2.5 dB move would hit them all, again and again
    sel = {TRACKS.index("25_LeadVox"), TRACKS.index("26_LeadVoxDT1"), TRACKS.index("15_Synth")}
    s = FakeStudio(TRACKS, lcd_delay=0.02, last_bank_fills=True, multi_selected=sel)
    s.refresh()
    m = Mixer(s.surface)
    before = dict(s.faders)
    with pytest.raises(RuntimeError, match="3 tracks are selected"):
        m.apply_balance([{"track": "25_LeadVox", "fader_change_db": 3.0}, {"track": "15_Synth", "fader_change_db": -2.5}], settle=0.05)
    assert s.faders == before   # nothing moved
