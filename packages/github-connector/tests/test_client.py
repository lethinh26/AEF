from datetime import UTC, datetime, timedelta

import httpx
import pytest
from aeo_github import GitHubAPIError, GitHubClient


@pytest.mark.asyncio
async def test_client_uses_get_and_attaches_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "api.github.com"
        assert request.headers["Authorization"] == "Bearer test-read-only-token"
        return httpx.Response(200, json={"ok": True})

    client = GitHubClient("test-read-only-token", transport=httpx.MockTransport(handler))
    try:
        assert await client.get_json("/repos/example/project") == {"ok": True}
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_rejects_paths_outside_repository_api() -> None:
    client = GitHubClient(None, transport=httpx.MockTransport(lambda _: httpx.Response(200)))
    try:
        with pytest.raises(ValueError):
            await client.get_json("/user")
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_classifies_missing_permissions_without_response_body() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            headers={"X-RateLimit-Remaining": "4999", "X-RateLimit-Reset": "1795348800"},
            json={"message": "sensitive upstream response"},
        )

    client = GitHubClient("token", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_permission_denied"
        assert raised.value.retryable is False
        assert raised.value.retry_after_seconds is None
        assert "sensitive upstream response" not in str(raised.value)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_classifies_headerless_secondary_rate_limit_as_retryable() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "4999"},
                json={"message": "You have exceeded a secondary rate limit. Please wait."},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is True
        assert raised.value.retry_after_seconds == 60
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_uses_minimum_wait_for_429_without_retry_headers() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(429, json={"message": "secondary rate limit"})
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is True
        assert raised.value.retry_after_seconds == 60
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_does_not_retry_primary_limit_without_a_usable_reset_deadline() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0"},
                json={"message": "API rate limit exceeded"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is False
        assert raised.value.retry_after_seconds is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_uses_the_later_primary_reset_when_retry_after_is_shorter() -> None:
    reset_at = int((datetime.now(UTC) + timedelta(seconds=120)).timestamp())
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": "10",
                    "X-RateLimit-Reset": str(reset_at),
                },
                json={"message": "API rate limit exceeded"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.retryable is True
        assert raised.value.retry_after_seconds >= 110
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_requires_primary_reset_even_when_retry_after_is_present() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                429,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": "60",
                },
                json={"message": "API rate limit exceeded"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.retryable is False
        assert raised.value.retry_after_seconds is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_rejects_negative_primary_reset_even_when_retry_after_is_present() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={
                    "X-RateLimit-Remaining": "0",
                    "Retry-After": "60",
                    "X-RateLimit-Reset": "-1",
                },
                json={"message": "API rate limit exceeded"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.retryable is False
        assert raised.value.retry_after_seconds is None
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_preserves_unrepresentably_large_retry_after_without_overflow() -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                429,
                headers={"Retry-After": "9" * 100},
                json={"message": "secondary rate limit"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is True
        assert raised.value.retry_after_seconds == 10**15
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["-1", "not-a-date"])
async def test_client_uses_secondary_minimum_for_unusable_retry_after(retry_after: str) -> None:
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={
                    "X-RateLimit-Remaining": "4999",
                    "Retry-After": retry_after,
                },
                json={"message": "You have exceeded a secondary rate limit."},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.retryable is True
        assert raised.value.retry_after_seconds == 60
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_follows_github_pagination_links() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json=[{"number": 1}, {"number": 2}],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/issues?per_page=2&page=2>; rel="next"'
                },
            )
        return httpx.Response(200, json=[{"number": 3}])

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await client.get_paginated_json(
            "/repos/example/project/issues", params={"per_page": 2}
        )
    finally:
        await client.aclose()

    assert [record["number"] for record in records] == [1, 2, 3]
    assert requested_pages == [1, 2]


@pytest.mark.asyncio
async def test_client_accepts_github_canonical_numeric_repository_pagination_links() -> None:
    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == "/repos/example/project/actions/runs":
            return httpx.Response(
                200,
                json={"workflow_runs": [{"id": 1}], "total_count": 2},
                headers={
                    "Link": '<https://api.github.com/repositories/123456/actions/runs?per_page=1&page=2>; rel="next"'
                },
            )
        return httpx.Response(200, json={"workflow_runs": [{"id": 2}], "total_count": 2})

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await client.get_paginated_json(
            "/repos/example/project/actions/runs",
            params={"per_page": 1},
            items_key="workflow_runs",
            repository_id=123456,
        )
    finally:
        await client.aclose()

    assert [record["id"] for record in records] == [1, 2]
    assert requested_paths == [
        "/repos/example/project/actions/runs",
        "/repositories/123456/actions/runs",
    ]


@pytest.mark.asyncio
async def test_client_rejects_numeric_repository_links_to_another_resource() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"workflow_runs": [], "total_count": 0},
                headers={
                    "Link": '<https://api.github.com/repositories/123456/issues?page=2>; rel="next"'
                },
            )
        ),
    )
    try:
        with pytest.raises(ValueError, match="pagination link"):
            await client.get_paginated_json(
                "/repos/example/project/actions/runs",
                items_key="workflow_runs",
                repository_id=123456,
            )
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_rejects_canonical_pagination_links_to_another_repository() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"workflow_runs": [], "total_count": 0},
                headers={
                    "Link": '<https://api.github.com/repositories/999999/actions/runs?page=2>; rel="next"'
                },
            )
        ),
    )
    try:
        with pytest.raises(ValueError, match="pagination link"):
            await client.get_paginated_json(
                "/repos/example/project/actions/runs",
                items_key="workflow_runs",
                repository_id=123456,
            )
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_stops_on_a_full_last_page_after_following_a_link() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json=[{"number": 1}, {"number": 2}],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/issues?per_page=2&page=2>; rel="next"'
                },
            )
        return httpx.Response(200, json=[{"number": 3}, {"number": 4}])

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await client.get_paginated_json(
            "/repos/example/project/issues", params={"per_page": 2}
        )
    finally:
        await client.aclose()

    assert [record["number"] for record in records] == [1, 2, 3, 4]
    assert requested_pages == [1, 2]


@pytest.mark.asyncio
async def test_client_rejects_pagination_links_outside_github_api() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=[{"number": 1}],
                headers={"Link": '<https://attacker.example/steal>; rel="next"'},
            )
        ),
    )
    try:
        with pytest.raises(ValueError, match="pagination link"):
            await client.get_paginated_json("/repos/example/project/issues", params={"per_page": 1})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_rejects_nonstandard_github_api_ports() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=[{"number": 1}],
                headers={
                    "Link": '<https://api.github.com:8443/repos/example/project/issues?per_page=1&page=2>; rel="next"'
                },
            )
        ),
    )
    try:
        with pytest.raises(ValueError, match="pagination link"):
            await client.get_paginated_json("/repos/example/project/issues", params={"per_page": 1})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_rejects_insecure_pagination_links() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=[{"number": 1}],
                headers={
                    "Link": '<http://api.github.com/repos/example/project/issues?page=2>; rel="next"'
                },
            )
        ),
    )
    try:
        with pytest.raises(ValueError, match="pagination link"):
            await client.get_paginated_json("/repos/example/project/issues", params={"per_page": 1})
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_stops_pagination_before_the_incremental_watermark() -> None:
    requested_pages: list[int] = []
    cutoff = datetime(2026, 11, 20, tzinfo=UTC)

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        requested_pages.append(page)
        if page == 1:
            return httpx.Response(
                200,
                json=[
                    {"number": 1, "updated_at": "2026-11-22T00:00:00Z"},
                    {"number": 2, "updated_at": "2026-11-21T00:00:00Z"},
                ],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/pulls?per_page=2&page=2>; rel="next"'
                },
            )
        if page == 2:
            return httpx.Response(
                200,
                json=[
                    {"number": 3, "updated_at": "2026-11-19T00:00:00Z"},
                    {"number": 4, "updated_at": "2026-11-18T00:00:00Z"},
                ],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/pulls?per_page=2&page=3>; rel="next"'
                },
            )
        raise AssertionError("pagination should stop after the page older than the watermark")

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await client.get_paginated_json(
            "/repos/example/project/pulls",
            params={"per_page": 2},
            stop_before=cutoff,
            timestamp_key="updated_at",
        )
    finally:
        await client.aclose()

    assert [record["number"] for record in records] == [1, 2]
    assert requested_pages == [1, 2]


@pytest.mark.asyncio
async def test_client_exposes_rate_limit_reset_as_retryable_delay() -> None:
    reset_at = int((datetime.now(UTC) + timedelta(seconds=90)).timestamp())
    client = GitHubClient(
        "token",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                403,
                headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_at)},
                json={"message": "rate limited"},
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_json("/repos/example/project")
        assert raised.value.code == "github_rate_limited"
        assert raised.value.retryable is True
        assert 1 <= raised.value.retry_after_seconds <= 90
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_fails_closed_when_pagination_exceeds_the_page_budget() -> None:
    client = GitHubClient(
        None,
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json=[{"number": 1}],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/issues?per_page=1&page=2>; rel="next"'
                },
            )
        ),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_paginated_json(
                "/repos/example/project/issues", params={"per_page": 1}, max_pages=1
            )
        assert raised.value.code == "github_pagination_limit_reached"
        assert raised.value.retryable is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_fails_closed_at_github_actions_search_result_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        runs = [{"id": (page - 1) * 100 + index} for index in range(1, 101)] if page <= 10 else []
        return httpx.Response(200, json={"workflow_runs": runs, "total_count": 1000})

    client = GitHubClient(
        None,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_paginated_json(
                "/repos/example/project/actions/runs",
                params={"per_page": 100, "created": ">=2026-10-23"},
                items_key="workflow_runs",
                repository_id=123456,
            )
        assert raised.value.code == "github_pagination_limit_reached"
        assert raised.value.retryable is False
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_client_allows_complete_unfiltered_workflow_run_collection_at_1000_results() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        requested_pages.append(page)
        runs = [{"id": (page - 1) * 100 + index} for index in range(1, 101)]
        headers = (
            {
                "Link": (
                    "<https://api.github.com/repositories/123456/actions/runs?"
                    f'per_page=100&page={page + 1}>; rel="next"'
                )
            }
            if page < 10
            else {}
        )
        return httpx.Response(
            200,
            json={"workflow_runs": runs, "total_count": 1000},
            headers=headers,
        )

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await client.get_paginated_json(
            "/repos/example/project/actions/runs",
            params={"per_page": 100},
            items_key="workflow_runs",
            repository_id=123456,
        )
    finally:
        await client.aclose()

    assert len(records) == 1000
    assert records[0]["id"] == 1
    assert records[-1]["id"] == 1000
    assert requested_pages == list(range(1, 11))


@pytest.mark.asyncio
async def test_client_fails_closed_when_workflow_total_count_exceeds_retrieved_records() -> None:
    requested_pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        requested_pages.append(page)
        runs = [{"id": index} for index in range(100)] if page == 1 else [{"id": 100}]
        return httpx.Response(
            200,
            json={"workflow_runs": runs, "total_count": 150},
        )

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(GitHubAPIError) as raised:
            await client.get_paginated_json(
                "/repos/example/project/actions/runs",
                params={"per_page": 100},
                items_key="workflow_runs",
                repository_id=123456,
            )
        assert raised.value.code == "github_pagination_limit_reached"
        assert raised.value.retryable is False
        assert requested_pages == [1, 2]
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"workflow_runs": []},
        {"workflow_runs": [{"id": 1}, {"id": 1}], "total_count": 2},
        {"workflow_runs": [{"id": 1}], "total_count": 0},
    ],
)
async def test_unstable_workflow_population_is_not_accepted(payload):
    client = GitHubClient(
        None, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
    )
    try:
        with pytest.raises(GitHubAPIError, match="github_workflow_population_unstable"):
            await client.get_paginated_json(
                "/repos/example/project/actions/runs",
                items_key="workflow_runs",
            )
    finally:
        await client.aclose()
