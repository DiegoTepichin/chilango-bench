from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolated_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep every test's response cache out of the user's real cache folder."""
    directory = tmp_path / "response-cache"
    monkeypatch.setenv("CHILANGO_CACHE_DIR", str(directory))
    return directory
