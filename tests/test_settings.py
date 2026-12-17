import sys
from pathlib import Path

import pytest

from wacli_mcp.settings import Settings


def _default_cache(home: Path, local_app_data: Path | None, xdg_cache_home: Path | None) -> Path:
    if sys.platform == "win32":
        return local_app_data or home / "AppData" / "Local"
    if sys.platform == "darwin":
        return home / "Library" / "Caches"
    return xdg_cache_home or home / ".cache"


@pytest.mark.parametrize("set_variables", [True, False])
def test_media_root_defaults_to_the_user_cache_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, set_variables: bool
) -> None:
    monkeypatch.delenv("WACLI_MCP_MEDIA_DIR")
    local_app_data, xdg_cache_home = tmp_path / "local", tmp_path / "xdg"
    if set_variables:
        monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
        monkeypatch.setenv("XDG_CACHE_HOME", str(xdg_cache_home))
    else:
        # An empty variable counts as unset.
        monkeypatch.setenv("LOCALAPPDATA", "")
        monkeypatch.setenv("XDG_CACHE_HOME", "")
        local_app_data = xdg_cache_home = None
    expected = _default_cache(Path.home(), local_app_data, xdg_cache_home) / "wacli-mcp" / "media"
    assert Settings().media_root == expected.expanduser().resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows variable names ignore case")
def test_media_root_reads_only_the_uppercase_variable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("WACLI_MCP_MEDIA_DIR")
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("xdg_cache_home", str(tmp_path / "lowercase"))
    expected = _default_cache(Path.home(), None, None) / "wacli-mcp" / "media"
    assert Settings().media_root == expected.expanduser().resolve()
