import re
from collections.abc import Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from math import ceil
from typing import Any

import httpx

GITHUB_API_BASE_URL = "https://api.github.com"
GITHUB_API_VERSION = "2022-11-28"
UNBOUNDED_RETRY_AFTER_SECONDS = 10**15


class GitHubAPIError(RuntimeError):
    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        retry_after_seconds: int | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.retry_after_seconds = retry_after_seconds
        self.retryable = (
            retryable
            if retryable is not None
            else code in {"github_rate_limited", "github_upstream_unavailable"}
            or status_code in {408, 425}
            or status_code >= 500
        )


class GitHubClient:
    """A deliberately read-only GitHub REST client. It exposes GET and no write methods."""

    MAX_PAGES_PER_RESOURCE = 100

    def __init__(
        self,
        token: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 20.0,
    ) -> None:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "AEO-Shadow-Observer/0.1",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=GITHUB_API_BASE_URL,
            headers=headers,
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            transport=transport,
        )

    @staticmethod
    def _validate_repository_path(path: str) -> None:
        if not path.startswith("/repos/") or ".." in path.split("/"):
            raise ValueError("GitHub API path is outside the repository read boundary")

    @staticmethod
    def _is_repository_api_path(path: str) -> bool:
        return ".." not in path.split("/") and (
            path.startswith("/repos/")
            or re.fullmatch(r"/repositories/[1-9][0-9]*(?:/.*)?", path) is not None
        )

    @staticmethod
    def _retry_after(response: httpx.Response, *, use_rate_limit_reset: bool = True) -> int | None:
        retry_delay: int | None = None
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                retry_value = retry_after.strip()
                if retry_value.lstrip("+").isascii() and retry_value.lstrip("+").isdigit():
                    digits = retry_value.lstrip("+").lstrip("0") or "0"
                    if len(digits) > 12:
                        retry_delay = UNBOUNDED_RETRY_AFTER_SECONDS
                    else:
                        retry_delay = int(digits)
                else:
                    retry_at = parsedate_to_datetime(retry_value)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    retry_delay = max(0, ceil((retry_at - datetime.now(UTC)).total_seconds()))
            except ValueError:
                pass
            except (TypeError, OverflowError):
                pass

        if not use_rate_limit_reset:
            return retry_delay
        reset_at = response.headers.get("X-RateLimit-Reset")
        if not reset_at:
            return None
        try:
            reset_timestamp = int(reset_at)
        except ValueError:
            return None
        if reset_timestamp < 0:
            return None
        reset_delay = max(0, reset_timestamp - int(datetime.now(UTC).timestamp()))
        # A depleted primary quota is not available until its reset, even if a
        # shorter Retry-After header is also present.
        return max(retry_delay or 0, reset_delay)

    @classmethod
    def _raise_for_error(cls, response: httpx.Response) -> None:
        if response.is_error:
            remaining_header = response.headers.get("X-RateLimit-Remaining")
            remaining = remaining_header.strip() if remaining_header else None
            has_retry_after = bool(response.headers.get("Retry-After"))
            try:
                payload = response.json()
            except ValueError:
                payload = None
            message = payload.get("message", "") if isinstance(payload, dict) else ""
            normalized_message = message.casefold() if isinstance(message, str) else ""
            secondary_rate_limit = any(
                marker in normalized_message
                for marker in ("secondary rate limit", "abuse detection", "rate limit exceeded")
            )
            rate_limited = response.status_code == 429 or (
                response.status_code == 403
                and (remaining == "0" or has_retry_after or secondary_rate_limit)
            )
            if rate_limited:
                code = "github_rate_limited"
                retryable = True
                if has_retry_after or remaining == "0":
                    retry_after = cls._retry_after(response, use_rate_limit_reset=remaining == "0")
                else:
                    # GitHub requires at least a one-minute wait for secondary limits.
                    # X-RateLimit-Reset is unrelated when the primary quota remains.
                    retry_after = 60
                if retry_after is None:
                    if remaining == "0":
                        # A depleted primary quota without a usable reset deadline
                        # cannot be retried safely; require operator reactivation.
                        retryable = False
                    else:
                        retry_after = 60
            else:
                retryable = None
                if response.status_code == 401:
                    code = "github_authentication_failed"
                elif response.status_code == 403:
                    code = "github_permission_denied"
                elif response.status_code == 404:
                    code = "github_resource_not_found"
                elif response.status_code >= 500:
                    code = "github_upstream_unavailable"
                else:
                    code = "github_api_request_failed"
            raise GitHubAPIError(
                status_code=response.status_code,
                code=code,
                retry_after_seconds=retry_after if rate_limited else None,
                retryable=retryable,
            )

    async def _get_response(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
    ) -> httpx.Response:
        if path.startswith("https://"):
            parsed = httpx.URL(path)
            if (
                parsed.scheme != "https"
                or parsed.host != "api.github.com"
                or parsed.port not in {None, 443}
                or not self._is_repository_api_path(parsed.path)
                or parsed.username
                or parsed.password
                or parsed.fragment
            ):
                raise ValueError("GitHub API URL is outside the repository read boundary")
        else:
            self._validate_repository_path(path)
        response = await self._client.get(path, params=params)
        self._raise_for_error(response)
        return response

    async def get_json(self, path: str, *, params: Mapping[str, str | int] | None = None) -> Any:
        response = await self._get_response(path, params=params)
        return response.json()

    @staticmethod
    def _is_before_watermark(item: Any, *, timestamp_key: str, watermark: datetime) -> bool:
        if not isinstance(item, dict):
            return False
        value = item.get(timestamp_key)
        if not isinstance(value, str):
            return False
        try:
            timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        return timestamp.astimezone(UTC) < watermark.astimezone(UTC)

    @staticmethod
    def _validate_next_link(
        next_url: str,
        *,
        expected_path: str,
        expected_repository_id: int | str | None = None,
    ) -> str:
        parsed = httpx.URL(next_url)
        expected_parts = expected_path.split("/", maxsplit=4)
        resource_suffix = f"/{expected_parts[4]}" if len(expected_parts) == 5 else ""
        canonical_repository_path = (
            re.fullmatch(
                rf"/repositories/{re.escape(str(expected_repository_id))}{re.escape(resource_suffix)}",
                parsed.path,
            )
            if expected_repository_id is not None
            else None
        )
        if (
            parsed.scheme != "https"
            or parsed.host != "api.github.com"
            or parsed.port not in {None, 443}
            or (parsed.path != expected_path and canonical_repository_path is None)
            or parsed.username
            or parsed.password
            or parsed.fragment
        ):
            raise ValueError("GitHub pagination link escaped the repository API boundary")
        return str(parsed)

    async def get_paginated_json(
        self,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        items_key: str | None = None,
        stop_before: datetime | None = None,
        timestamp_key: str = "updated_at",
        max_pages: int | None = None,
        repository_id: int | str | None = None,
    ) -> list[Any]:
        """Read every page, with an optional descending-time cutoff for incremental syncs."""
        self._validate_repository_path(path)
        page_limit = self.MAX_PAGES_PER_RESOURCE if max_pages is None else max_pages
        if page_limit < 1:
            raise ValueError("max_pages must be positive")

        base_params = dict(params or {})
        try:
            per_page = int(base_params.get("per_page", 100))
            page_number = int(base_params.get("page", 1))
        except (TypeError, ValueError) as error:
            raise ValueError("GitHub pagination parameters must be integers") from error
        if per_page < 1 or per_page > 100 or page_number < 1:
            raise ValueError("GitHub pagination parameters are outside supported bounds")

        current_path = path
        current_params: Mapping[str, str | int] | None = base_params
        following_link = False
        records: list[Any] = []
        reported_total_count: int | None = None

        for page_index in range(1, page_limit + 1):
            response = await self._get_response(current_path, params=current_params)
            payload = response.json()
            if items_key is not None:
                if not isinstance(payload, dict):
                    raise ValueError("GitHub collection endpoint returned an invalid payload")
                page_items = payload.get(items_key)
                total_count = payload.get("total_count")
                if items_key == "workflow_runs" and (
                    type(total_count) is not int
                    or total_count < 0
                    or (reported_total_count is not None and reported_total_count != total_count)
                ):
                    raise GitHubAPIError(
                        status_code=502, code="github_workflow_population_unstable", retryable=True
                    )
                if isinstance(total_count, int) and total_count >= 0:
                    reported_total_count = total_count
            else:
                page_items = payload
            if not isinstance(page_items, list):
                raise ValueError("GitHub list endpoint returned an invalid payload")

            if stop_before is None:
                records.extend(page_items)
            else:
                records.extend(
                    item
                    for item in page_items
                    if not self._is_before_watermark(
                        item, timestamp_key=timestamp_key, watermark=stop_before
                    )
                )
                if page_items and all(
                    self._is_before_watermark(
                        item, timestamp_key=timestamp_key, watermark=stop_before
                    )
                    for item in page_items
                ):
                    break

            next_link = response.links.get("next")
            if next_link is not None:
                current_path = self._validate_next_link(
                    next_link["url"],
                    expected_path=path,
                    expected_repository_id=repository_id,
                )
                current_params = None
                following_link = True
            elif "Link" in response.headers or following_link:
                break
            elif len(page_items) == per_page:
                page_number += 1
                current_path = path
                current_params = {**base_params, "page": page_number}
            else:
                break

            if page_index == page_limit:
                raise GitHubAPIError(
                    status_code=422,
                    code="github_pagination_limit_reached",
                    retryable=False,
                )

        if (
            stop_before is None
            and reported_total_count is not None
            and reported_total_count > len(records)
        ):
            raise GitHubAPIError(
                status_code=422,
                code="github_pagination_limit_reached",
                retryable=False,
            )
        if (
            items_key == "workflow_runs"
            and "created" in base_params
            and reported_total_count is not None
            and reported_total_count >= 1000
        ):
            raise GitHubAPIError(
                status_code=422,
                code="github_pagination_limit_reached",
                retryable=False,
            )
        if items_key == "workflow_runs" and stop_before is None:
            ids = [record.get("id") for record in records if isinstance(record, dict)]
            if (
                len(ids) != len(records)
                or any(type(value) is not int for value in ids)
                or len(set(ids)) != len(records)
                or len(records) != reported_total_count
            ):
                raise GitHubAPIError(
                    status_code=502, code="github_workflow_population_unstable", retryable=True
                )
        return records

    async def aclose(self) -> None:
        await self._client.aclose()
