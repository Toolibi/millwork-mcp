import pytest


@pytest.fixture(autouse=True)
def _private_approval_keys(tmp_path, monkeypatch):
    """Each test gets its own approval key and used-code list."""
    monkeypatch.setenv("MILLWORK_KEY_DIR", str(tmp_path / ".keys"))
    monkeypatch.delenv("MILLWORK_APPROVAL_SECRET", raising=False)
