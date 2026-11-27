from datetime import UTC, datetime

import httpx
import pytest
from aeo_github import GitHubClient, collect_repository_snapshot


@pytest.mark.asyncio
async def test_snapshot_collects_repository_ci_and_work_tracking_metadata() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/repos/example/project":
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "full_name": "example/project",
                    "private": False,
                    "default_branch": "main",
                    "updated_at": "2026-11-20T10:00:00Z",
                    "html_url": "https://github.com/example/project",
                },
            )
        if path.endswith("/commits"):
            return httpx.Response(200, json=[])
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        if path.endswith("/issues"):
            return httpx.Response(
                200,
                json=[
                    {
                        "number": 2,
                        "title": "An issue",
                        "updated_at": "2026-11-20T10:00:00Z",
                        "html_url": "https://github.com/example/project/issues/2",
                    }
                ],
            )
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": [], "total_count": 0})
        return httpx.Response(404)

    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await collect_repository_snapshot(client, "example/project")
    finally:
        await client.aclose()

    assert [record.event_type for record in records] == [
        "github.repository.snapshot",
        "github.issue.observed",
    ]
    assert all(record.classification == "public" for record in records)
    assert len(requests) == 5
    assert all(request.method == "GET" for request in requests)


@pytest.mark.asyncio
async def test_snapshot_paginates_collections_and_uses_independent_watermarks() -> None:
    requests: list[httpx.Request] = []
    commits = [
        {
            "sha": f"commit-{number}",
            "commit": {
                "message": f"Commit {number}",
                "author": {"name": "Author", "date": "2026-11-22T10:00:00Z"},
            },
            "html_url": f"https://github.com/example/project/commit/{number}",
        }
        for number in range(1, 4)
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == "/repos/example/project":
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "full_name": "example/project",
                    "private": False,
                    "default_branch": "main",
                    "updated_at": "2026-11-22T10:00:00Z",
                    "html_url": "https://github.com/example/project",
                },
            )
        if path.endswith("/commits"):
            if request.url.params.get("page") == "2":
                return httpx.Response(200, json=commits[2:])
            return httpx.Response(
                200,
                json=commits[:2],
                headers={
                    "Link": '<https://api.github.com/repos/example/project/commits?per_page=100&page=2&since=2026-11-20T00%3A00%3A00%2B00%3A00>; rel="next"'
                },
            )
        if path.endswith("/pulls"):
            return httpx.Response(200, json=[])
        if path.endswith("/issues"):
            return httpx.Response(200, json=[])
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": [], "total_count": 0})
        return httpx.Response(404)

    watermarks = {
        "commits": datetime(2026, 11, 20, tzinfo=UTC),
        "pull_requests": datetime(2026, 11, 19, tzinfo=UTC),
        "issues": datetime(2026, 11, 18, tzinfo=UTC),
        "workflow_runs": datetime(2026, 11, 17, tzinfo=UTC),
    }
    client = GitHubClient(None, transport=httpx.MockTransport(handler))
    try:
        records = await collect_repository_snapshot(
            client, "example/project", resource_watermarks=watermarks
        )
    finally:
        await client.aclose()

    assert sum(record.event_type == "github.commit.observed" for record in records) == 3
    assert (
        next(request for request in requests if request.url.path.endswith("/commits")).url.params[
            "since"
        ]
        == "2026-11-20T00:00:00+00:00"
    )
    issue_request = next(request for request in requests if request.url.path.endswith("/issues"))
    assert issue_request.url.params["since"] == "2026-11-18T00:00:00+00:00"
    workflow_request = next(
        request for request in requests if request.url.path.endswith("/actions/runs")
    )
    assert workflow_request.url.params["created"] == ">=2026-11-17"
    assert sum(request.url.path.endswith("/commits") for request in requests) == 2


def test_repository_slug_validation_rejects_path_traversal() -> None:
    from aeo_github.sync import validate_repository_slug

    with pytest.raises(ValueError):
        validate_repository_slug("example/../secrets")
