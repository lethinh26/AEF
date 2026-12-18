import json
import logging

import pytest
from aeo_contracts.redaction import Redactor
from aeo_platform.config import Settings, runtime_redactor
from aeo_platform.logging import RedactingFormatter, redact_structured_event


def test_runtime_redactor_masks_configured_secrets_and_encoded_database_password():
    settings = Settings(
        _env_file=None,
        github_token="fixture-github-value",
        s3_secret_key="fixture-object-value",
        database_url="postgresql+asyncpg://user:fixture%40db@localhost/db",
    )
    redactor = runtime_redactor(settings)
    for value in ("fixture-github-value", "fixture-object-value", "fixture@db", "fixture%40db"):
        assert value not in redactor.text(f"value: {value}")


def test_structured_log_scrubs_nested_payload_and_formatted_exception():
    redactor = Redactor(("fixture-opaque",))
    process = redact_structured_event(redactor)
    result = process(None, "error", {"event": "error", "nested": {"password": "fixture-plain"},
                                     "exception": "RuntimeError: fixture-opaque"})
    rendered = json.dumps(result)
    assert "fixture-plain" not in rendered
    assert "fixture-opaque" not in rendered
    assert result["event"] == "error"
    assert process(None, "info", {"event": object()}) == {
        "event": "log_entry_withheld", "reason": "redaction_failed"
    }


def test_stdlib_formatter_scrubs_interpolated_messages_and_tracebacks(caplog):
    formatter = RedactingFormatter(logging.Formatter("%(message)s"), Redactor(("fixture-opaque",)))
    handler = caplog.handler
    original = handler.formatter
    handler.setFormatter(formatter)
    try:
        with pytest.raises(RuntimeError):
            try:
                raise RuntimeError("fixture-opaque")
            except RuntimeError:
                logging.getLogger("redaction-fixture").exception("password=%s", "fixture-message")
                raise
        assert "fixture-message" not in caplog.text
        assert "fixture-opaque" not in caplog.text
        assert "RuntimeError" in caplog.text
    finally:
        handler.setFormatter(original)
