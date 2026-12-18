import pytest
from aeo_platform.bootstrap import (
    REPOSITORY_DISPLAY_NAMES,
    merge_github_asset_metadata,
    parse_repository_slug,
)


def test_parse_repository_slug() -> None:
    assert parse_repository_slug("lethinh26/Clucky") == ("lethinh26", "Clucky")


def test_configured_repository_display_names_are_friendly() -> None:
    assert REPOSITORY_DISPLAY_NAMES == {
        "lethinh26/Clucky": "Clucky",
        "lethinh26/Llms-System": "New-API",
    }


def test_bootstrap_preserves_observed_repository_metadata() -> None:
    merged = merge_github_asset_metadata(
        {
            "default_branch": "main",
            "language": "Go",
            "private": True,
            "last_observed_at": "2026-11-22T14:00:00Z",
        },
        "lethinh26/Llms-System",
    )

    assert merged == {
        "provider": "github",
        "external_id": "lethinh26/Llms-System",
        "default_branch": "main",
        "language": "Go",
        "private": True,
        "last_observed_at": "2026-11-22T14:00:00Z",
    }


@pytest.mark.parametrize("value", ["owner", "owner/repo/extra", "../repo", "owner/../repo"])
def test_parse_repository_slug_rejects_invalid_values(value: str) -> None:
    with pytest.raises(ValueError):
        parse_repository_slug(value)
