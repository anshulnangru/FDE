import json
import logging

import pytest
from pydantic import ValidationError

from logs import JsonFormatter
from settings import Settings

ENV = {"POSTGRES_PASSWORD": "pg-secret", "APP_DB_PASSWORD": "app-secret"}


def test_settings_load_from_env(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    s = Settings(_env_file=None)
    assert s.postgres_port == 5433
    assert s.postgres_dsn == "postgresql://assurance:pg-secret@127.0.0.1:5433/assurance?sslmode=prefer"


def test_secrets_never_appear_in_repr(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    text = repr(Settings(_env_file=None))
    assert "pg-secret" not in text and "app-secret" not in text


def test_missing_password_fails_closed(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_json_log_line_has_fields_and_extras():
    record = logging.LogRecord("assurance.test", logging.WARNING, __file__, 1, "hold %s", ("INV-1",), None)
    record.tenant_id = "t1"
    line = json.loads(JsonFormatter().format(record))
    assert line["level"] == "WARNING"
    assert line["logger"] == "assurance.test"
    assert line["msg"] == "hold INV-1"
    assert line["tenant_id"] == "t1"
    assert "ts" in line


def test_json_log_includes_exception():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    line = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in line["exc"]
