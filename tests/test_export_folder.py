import asyncio
import os

import pytest

from overlord import config, server


def _call(app, args):
    return asyncio.run(app.call_tool("export_folder", args))


def test_export_folder_sets_and_explains(tmp_path, monkeypatch):
    monkeypatch.setenv("OVERLORD_DATA_DIR", str(tmp_path / "data"))
    app = server.build_server()
    folder = tmp_path / "Songs" / "Cage Full (Practice Mix)" / "Mixdown"
    folder.mkdir(parents=True)
    r = _call(app, {"path": str(folder)})
    assert str(folder) in str(r)
    assert config.load_settings()["studio_export_dir"] == str(folder)

    with pytest.raises(Exception) as missing:
        _call(app, {"path": str(tmp_path / "nope")})
    assert "doesn't exist" in str(missing.value)

    if os.geteuid() != 0:   # root can read anything, so this check only means something as a user
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0)
        try:
            with pytest.raises(Exception) as blocked:
                _call(app, {"path": str(locked)})
            assert "Full Disk Access" in str(blocked.value)
        finally:
            locked.chmod(0o755)
