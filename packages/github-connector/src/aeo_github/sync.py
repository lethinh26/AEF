from datetime import datetime
from urllib.parse import quote

from aeo_github.client import GitHubClient
from aeo_github.normalize import (
    NormalizedObservation,
    normalize_commit,
    normalize_issue,
    normalize_pull_request,
    normalize_repository,
    normalize_workflow_run,
)


def validate_repository_slug(value: str) -> tuple[str, str]:
    parts = value.strip().split("/")
    if len(parts) != 2:
        raise ValueError("Repository must use the owner/repository format")
    owner, repository = parts
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_."
    if not owner or not repository or any(char not in allowed for char in owner + repository):
        raise ValueError("Repository slug contains unsupported characters")
    return owner, repository


async def collect_repository_snapshot(
    client: GitHubClient,
    repository_slug: str,
    *,
    since: datetime | None = None,
    resource_watermarks: dict[str, datetime] | None = None,
) -> list[NormalizedObservation]:
    owner, repository = validate_repository_slug(repository_slug)
    owner_path = quote(owner, safe="")
    repository_path = quote(repository, safe="")
    prefix = f"/repos/{owner_path}/{repository_path}"
    per_page = 100

    watermarks = resource_watermarks or {}
    commits_since = watermarks.get("commits", since)
    pulls_since = watermarks.get("pull_requests", since)
    issues_since = watermarks.get("issues", since)
    workflows_since = watermarks.get("workflow_runs", since)

    repository_data = await client.get_json(prefix)
    if not isinstance(repository_data, dict) or type(repository_data.get("id")) is not int:
        raise ValueError("GitHub repository endpoint returned an invalid payload")
    repository_id = repository_data["id"]
    commits_params: dict[str, str | int] = {"per_page": per_page}
    if commits_since is not None:
        commits_params["since"] = commits_since.isoformat()

    commits = await client.get_paginated_json(
        f"{prefix}/commits", params=commits_params, repository_id=repository_id
    )
    pulls = await client.get_paginated_json(
        f"{prefix}/pulls",
        params={"state": "all", "sort": "updated", "direction": "desc", "per_page": per_page},
        stop_before=pulls_since,
        timestamp_key="updated_at",
        repository_id=repository_id,
    )
    issues_params: dict[str, str | int] = {
        "state": "all",
        "sort": "updated",
        "direction": "desc",
        "per_page": per_page,
    }
    if issues_since is not None:
        issues_params["since"] = issues_since.isoformat()
    issues = await client.get_paginated_json(
        f"{prefix}/issues",
        params=issues_params,
        repository_id=repository_id,
    )
    workflow_params: dict[str, str | int] = {"per_page": per_page}
    if workflows_since is not None:
        workflow_params["created"] = f">={workflows_since.date().isoformat()}"
    workflow_runs = await client.get_paginated_json(
        f"{prefix}/actions/runs",
        params=workflow_params,
        items_key="workflow_runs",
        repository_id=repository_id,
    )

    if not all(isinstance(items, list) for items in (commits, pulls, issues)):
        raise ValueError("GitHub list endpoint returned an invalid payload")
    if not isinstance(workflow_runs, list) or any(
        not isinstance(item, dict) for item in workflow_runs
    ):
        raise ValueError("GitHub workflow list contains an invalid item")
    classification = "internal" if repository_data.get("private") else "public"
    observations = [normalize_repository(repository_data)]
    observations.extend(
        normalize_commit(item, classification=classification)
        for item in commits
        if isinstance(item, dict)
    )
    observations.extend(
        normalize_pull_request(item, classification=classification)
        for item in pulls
        if isinstance(item, dict)
    )
    observations.extend(
        normalize_issue(item, classification=classification)
        for item in issues
        if isinstance(item, dict) and "pull_request" not in item
    )
    observations.extend(
        normalize_workflow_run(item, classification=classification)
        for item in workflow_runs
        if isinstance(item, dict)
    )
    return observations
