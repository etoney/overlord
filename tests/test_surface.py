import pytest

from fake_host import FakeStudio
from overlord import config
from overlord.mcu import MASTER, MCUSurface
from overlord.mixer import Mixer, parse_number, parse_pan

TRACKS = ["Kick", "Snare", "Overheads", "Bass", "Rhythm L", "Rhythm R", "Lead Gtr", "Vocal",
          "Vox Dbl", "Synth Pad", "FX Riser", "Room"]


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERLORD_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OVERLORD_BOUNCE_DIR", str(tmp_path / "bounces"))


@pytest.fixture
def studio():
    s = FakeStudio(TRACKS)
    s.refresh()
    return s


def test_lcd_and_state(studio):
    snap = studio.surface.snapshot()
    assert snap["strips"][0]["name"] == "Kick"
    assert snap["strips"][2]["name"] == "Overhea"
    assert snap["strips"][0]["display"] == "-1.0"  # overview shows volumes
    assert snap["strips"][3]["fader"] == pytest.approx(0.76, abs=1e-3)


def test_handshake_reply():
    out = []
    s = MCUSurface(out.append)
    s.handle([0xF0, 0, 0, 0x66, 0x14, 0x00, 0xF7])
    assert out and out[0][5] == 0x01 and out[0][-1] == 0xF7
    s.handle([0xF0, 0, 0, 0x66, 0x14, 0x02, *([0] * 11), 0xF7])
    assert out[-1][5] == 0x03


def test_fader_touch_move_release(studio):
    studio.surface.set_fader(1, 0.25)
    msgs = studio.sent_back[-3:]
    assert msgs[0] == [0x90, 0x69, 0x7F]
    assert msgs[1][0] == 0xE1
    assert msgs[2] == [0x90, 0x69, 0x00]
    assert studio.faders[1] == pytest.approx(0.25, abs=1e-3)


def test_find_track_across_banks(studio):
    m = Mixer(studio.surface)
    assert m.resolve("Snare") == 1
    strip = m.resolve("Synth Pad")
    assert studio.offset == 8 and strip == 1
    strip = m.resolve("kick")  # back to the first bank
    assert studio.offset == 0 and strip == 0
    with pytest.raises(LookupError):
        m.resolve("Tuba")
    assert m.resolve("3") == 2
    assert m.resolve("Lead Guitar") == 6  # display shows "Lead G"
    assert m.resolve("master") == MASTER


def test_fader_db_roundtrip(studio):
    m = Mixer(studio.surface)
    for db in (-30, -12, -3.5, 0, 4):
        assert m.pos_to_db(m.db_to_pos(db)) == pytest.approx(db, abs=1e-6)
    info = m.set_fader_db(m.resolve("Bass"), -6)
    assert info["db"] == pytest.approx(-6, abs=0.05)
    info = m.nudge_fader_db(3, -1.5)
    assert info["db"] == pytest.approx(-7.5, abs=0.05)


def test_calibration_saved(studio):
    m = Mixer(studio.surface)
    assert not m.is_calibrated()
    m.save_fader_curve([(0.1, -60), (0.5, -10), (0.8, 0), (1.0, 6)])
    assert m.is_calibrated()
    assert m.pos_to_db(0.8) == pytest.approx(0)
    assert config.load_settings()["fader_curve"][0] == [0.0, -144.0]


def test_mute_toggle(studio):
    m = Mixer(studio.surface)
    strip = m.resolve("Vocal")
    assert m.set_button("mute", strip, True) is True
    assert studio.mutes[7] is True
    assert m.set_button("mute", strip, True) is True  # already on: no press
    assert studio.mutes[7] is True
    assert m.set_button("mute", strip, False) is False


def test_set_pan_via_pan_focus(studio):
    m = Mixer(studio.surface)
    m.set_button("select", 6, True)  # user had track 7 selected
    m.set_button("rec", 0, True)  # ...and tracks 1 and 7 armed
    arms_before = dict(studio.arms)
    res = m.set_pan(m.resolve("5"), -60)
    assert studio.arms == arms_before
    assert res["within_tolerance"], res
    assert studio.pans[4] == -60
    assert studio.view == "overview"  # back to names afterwards
    assert studio.selected == 6  # old selection restored
    assert m.names()[0] == "Kick"
    with pytest.raises(LookupError, match="ambiguous"):
        m.resolve("Rhythm R")  # both rhythm tracks show as "Rhythm"
    m.set_pan(m.resolve("6"), 37)
    assert abs(studio.pans[5] - 37) <= 1
    m.set_pan(m.resolve("6"), 0)
    assert studio.pans[5] == 0


def test_find_track_from_pan_focus(studio):
    m = Mixer(studio.surface)
    m.set_button("select", 0, True)
    m.set_knob_mode("pan_focus")
    assert m.view() == "pan_focus"
    assert m.resolve("Bass") == 3  # switches back to the overview to read names
    assert studio.view == "overview"


def test_parsers():
    assert parse_pan('<L>') == -100 and parse_pan('<R>') == 100 and parse_pan('<C>') == 0
    assert parse_pan("<C>") == 0
    assert parse_pan("L50") == -50
    assert parse_pan("R 25") == 25
    assert parse_pan("30L") == -30
    assert parse_number("-18.0dB") == -18.0
    assert parse_number("2.5k") == 2500
    assert parse_number("") is None
