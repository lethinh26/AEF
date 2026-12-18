"""Dedicated delivery adapter. Observer credentials/client are never reused here."""

from urllib.parse import quote

import httpx
from aeo_contracts.pr_delivery import PRDeliveryPins, PRObservation

from aeo_github.client import GITHUB_API_BASE_URL, GITHUB_API_VERSION


class RemoteDeliveryError(RuntimeError):
    """No raw remote payload or credential is retained."""


class GitHubPRDelivery:
    """Trusted adapter instance bound to one operation and repository.

    Installation must provide a tenant-scoped transport/credential. No default
    transport is installed; tests use only MockTransport. Never follows redirects.
    """

    def __init__(
        self,
        pins: PRDeliveryPins,
        *,
        transport: httpx.AsyncBaseTransport,
        token: str | None = None,
    ):
        pins = PRDeliveryPins.model_validate(pins.model_dump(mode="python"))
        self.pins = pins
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": GITHUB_API_VERSION,
            "User-Agent": "AEO-PR-Delivery/0.1",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=GITHUB_API_BASE_URL,
            transport=transport,
            headers=headers,
            follow_redirects=False,
            timeout=3.0,
            trust_env=False,
        )
        self._path = f"/repos/{pins.repository}"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self._client.aclose()

    async def _get(self, suffix="", *, params=None):
        response = await self._client.get(self._path + suffix, params=params)
        if response.status_code != 200:
            raise RemoteDeliveryError("remote_read_unavailable")
        return response.json()

    def _repository_matches(self, repo):
        return (
            isinstance(repo, dict)
            and type(repo.get("id")) is int
            and repo["id"] == self.pins.repository_id
            and isinstance(repo.get("full_name"), str)
            and repo["full_name"].casefold() == self.pins.repository.casefold()
        )

    async def _require_repository(self):
        if not self._repository_matches(await self._get()):
            raise RemoteDeliveryError("remote_repository_mismatch")

    async def _check_ref(self, branch, commit):
        result = await self._get("/git/ref/heads/" + quote(branch, safe="/"))
        if not (
            isinstance(result, dict)
            and result.get("ref") == "refs/heads/" + branch
            and isinstance(result.get("object"), dict)
            and result["object"].get("type") == "commit"
            and result["object"].get("sha") == commit
        ):
            raise RemoteDeliveryError("remote_ref_mismatch")

    async def _pulls(self):
        owner = self.pins.repository.split("/")[0]
        result = []
        for page in range(1, 6):
            response = await self._client.get(
                self._path + "/pulls",
                params={
                    "head": f"{owner}:{self.pins.target.branch}",
                    "state": "all",
                    "per_page": 100,
                    "page": page,
                },
            )
            if response.status_code != 200:
                raise RemoteDeliveryError("remote_read_unavailable")
            items = response.json()
            if not isinstance(items, list) or len(items) > 100:
                raise RemoteDeliveryError("invalid_remote_collection")
            result.extend(items)
            if len(items) < 100 and "next" not in response.links:
                return result
        raise RemoteDeliveryError("remote_collection_bound_exceeded")

    async def preflight(self):
        await self._require_repository()
        await self._check_ref(self.pins.target.base_branch, self.pins.target.base_commit)
        await self._check_ref(self.pins.target.branch, self.pins.head_commit)
        if await self._pulls():
            raise RemoteDeliveryError("remote_branch_already_has_pr")

    async def create_once(self):
        # A successful POST response is not accepted as delivery evidence.
        # This method is called only after the durable one-shot boundary.
        response = await self._client.post(
            self._path + "/pulls",
            json={
                "title": f"AEO mission {self.pins.mission_id}",
                "body": self.pins.marker,
                "head": self.pins.target.branch,
                "base": self.pins.target.base_branch,
                "draft": True,
            },
        )
        if response.status_code != 201:
            raise RemoteDeliveryError("remote_create_unconfirmed")

    def _observation(self, item):
        if not isinstance(item, dict) or item.get("body") != self.pins.marker:
            return None
        head, base = item.get("head"), item.get("base")
        if not (
            isinstance(head, dict)
            and isinstance(base, dict)
            and self._repository_matches(head.get("repo"))
            and self._repository_matches(base.get("repo"))
            and head.get("ref") == self.pins.target.branch
            and base.get("ref") == self.pins.target.base_branch
            and head.get("sha") == self.pins.head_commit
            and base.get("sha") == self.pins.target.base_commit
            and type(item.get("number")) is int
            and 0 < item["number"] <= 2**63 - 1
        ):
            raise RemoteDeliveryError("remote_pr_pin_mismatch")
        return PRObservation(
            repository_id=self.pins.repository_id,
            number=item["number"],
            head_commit=head["sha"],
            base_commit=base["sha"],
            head_branch=head["ref"],
            base_branch=base["ref"],
            marker=item["body"],
        )

    async def find(self) -> PRObservation | None:
        await self._require_repository()
        items = await self._pulls()
        # Fail closed if any other PR is present on the dedicated branch.
        # Never choose arbitrarily among duplicate/corrupt matches.
        if len(items) != 1:
            return None
        return self._observation(items[0])
