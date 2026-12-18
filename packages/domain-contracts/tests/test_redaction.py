import json

import pytest
from aeo_contracts.redaction import MARKER, Redactor


def test_uri_userinfo_with_empty_username_and_multiple_colons():
    for userinfo in (":abc", "user:a:b"):
        assert Redactor().text(f"db://{userinfo}@host/path") == "db://[REDACTED]@host/path"


@pytest.mark.parametrize(
    ("message", "sensitive"),
    [
        ('Authorization: Bearer fixture-authorization-value', 'fixture-authorization-value'),
        ('password="fixture multiple words"', 'fixture multiple words'),
        ('{"client_secret": "fixture quoted value"}', 'fixture quoted value'),
        ('postgresql://user:fixture-db-value@localhost/db', 'fixture-db-value'),
        ('-----BEGIN PRIVATE KEY-----\nfixture-private-content\n-----END PRIVATE KEY-----', 'fixture-private-content'),
        ('contact dev@example.test', 'dev@example.test'),
        ('Cookie: session=fixture-first; other=fixture-second', 'fixture-second'),
    ],
)
def test_text_redaction_handles_sensitive_representations(message, sensitive):
    redactor = Redactor()
    result = redactor.text(message)
    assert sensitive not in result
    assert redactor.text(result) == result


def test_nested_document_redacts_keys_and_configured_values_without_changing_safe_fields():
    redactor = Redactor(("fixture-unlabelled-secret",))
    result = redactor.document({
        "count": 4,
        "private": False,
        "nested": [{"Authorization": {"scheme": "unknown", "value": "fixture-raw"}},
                   "before fixture-unlabelled-secret after"],
        "password": "fixture-multi-word password",
    })
    assert result == {
        "count": 4, "private": False,
        "nested": [{"Authorization": MARKER}, f"before {MARKER} after"],
        "password": MARKER,
    }
    assert "fixture-" not in json.dumps(result)
    assert "fixture-unlabelled-secret" not in repr(redactor)


def test_document_rejects_key_collisions_and_unsupported_types():
    redactor = Redactor(("fixture-one", "fixture-two"))
    with pytest.raises(ValueError, match="ambiguous"):
        redactor.document({"fixture-one": "a", "fixture-two": "b"})
    with pytest.raises(ValueError, match="Unsupported"):
        redactor.document({"object": object()})
