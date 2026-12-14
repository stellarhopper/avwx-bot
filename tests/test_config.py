from pathlib import Path

import pytest

from bot import config


def test_db_path_precedence(monkeypatch):
    monkeypatch.setenv("DB_PATH", "/tmp/x.db")
    monkeypatch.setenv("STATE_DIRECTORY", "/var/lib/avwx-bot")
    assert config.database_path() == Path("/tmp/x.db")
    # An empty DB_PATH (copied from .env.example) must not win over systemd's directory.
    monkeypatch.setenv("DB_PATH", "")
    assert config.database_path() == Path("/var/lib/avwx-bot/avwx.db")
    monkeypatch.delenv("STATE_DIRECTORY")
    assert config.database_path() == config.ROOT / "data" / "avwx.db"


def test_host_daily_limits(monkeypatch):
    monkeypatch.setenv("CHAT_HOST_DAILY_USD", "1222394252122915007:1, 42:2.5")
    assert config._usd_by_guild("CHAT_HOST_DAILY_USD") == {1222394252122915007: 1.0, 42: 2.5}
    monkeypatch.setenv("CHAT_HOST_DAILY_USD", "")
    assert config._usd_by_guild("CHAT_HOST_DAILY_USD") == {}
    for bad in ("1222394252122915007", "x:1", "42:-1"):
        monkeypatch.setenv("CHAT_HOST_DAILY_USD", bad)
        with pytest.raises(SystemExit):
            config._usd_by_guild("CHAT_HOST_DAILY_USD")
