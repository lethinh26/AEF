import pytest
from aeo_api import auth
from aeo_platform.config import Settings


@pytest.fixture
def local_observer(monkeypatch):
    settings = Settings(_env_file=None, environment="local", auth_mode="local_observer")
    monkeypatch.setattr(auth, "get_settings", lambda: settings)