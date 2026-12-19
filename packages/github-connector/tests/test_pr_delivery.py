"""Unit tests for hardened GitHubPRDelivery using httpx.MockTransport only."""

from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
from aeo_contracts.missions import MissionTarget
from aeo_contracts.pr_delivery import PRDeliveryPins
from aeo_github.pr_delivery import MAX_RESPONSE_BYTES, GitHubPRDelivery, RemoteDeliveryError

BASE, HEAD, MOVED, SECRET = "a" * 40, "b" * 40, "c" * 40, "ghs_delivery_secret_never_leak"
REPO, PATH, UID = {"id": 4242, "full_name": "fixture/repo"}, "/repos/fixture/repo", uuid4()
REFS = f"{PATH}/git/ref/heads"
PINS = PRDeliveryPins(
    operation_id=UID,
    tenant_id=UID,
    mission_id=UID,
    plan_version=1,
    target=MissionTarget(asset_id=UID, base_commit=BASE, base_branch="main", branch="aeo/r1"),
    artifact_digest="sha256:" + "1" * 64,
    repository="fixture/repo",
    repository_id=4242,
    head_commit=HEAD,
)


class _Chunks(httpx.AsyncByteStream):
    yielded = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(10):
            self.yielded += 1
            yield b"x" * (512 * 1024)


def _pr(**overrides) -> dict:
    return {
        "number": 7,
        "state": "open",
        "draft": True,
        "body": PINS.marker,
        "head": {"ref": "aeo/r1", "sha": HEAD, "repo": REPO},
        "base": {"ref": "main", "sha": BASE, "repo": REPO},
        **overrides,
    }


def _transport(*, base=BASE, head=HEAD, pulls=(), post=None, pulls_resp=None):
    calls, items = [], list(pulls)
    routes = {
        PATH: REPO,
        f"{REFS}/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": base}},
        f"{REFS}/aeo/r1": {"ref": "refs/heads/aeo/r1", "object": {"type": "commit", "sha": head}},
    }

    def handle(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.method == "POST":
            if post is None:
                items.append(_pr())
            return post if post is not None else httpx.Response(201, json={"number": 7})
        if req.url.path == f"{PATH}/pulls":
            return pulls_resp if pulls_resp is not None else httpx.Response(200, json=items)
        body = routes.get(req.url.path)
        return httpx.Response(200, json=body) if body is not None else httpx.Response(404)

    return httpx.MockTransport(handle), calls


async def test_preflight_create_and_find_success() -> None:
    transport, calls = _transport()
    async with GitHubPRDelivery(PINS, transport=transport) as client:
        await client.preflight()
        await client.create_once()
        obs = await client.find()
    assert obs is not None and (obs.repository_id, obs.number) == (4242, 7)
    assert (obs.head_commit, obs.base_commit, obs.marker) == (HEAD, BASE, PINS.marker)
    assert calls == [
        *[("GET", path) for path in (PATH, f"{REFS}/main", f"{REFS}/aeo/r1", f"{PATH}/pulls")],
        ("POST", f"{PATH}/pulls"),
        *[("GET", path) for path in (PATH, f"{PATH}/pulls", f"{REFS}/main", f"{REFS}/aeo/r1")],
    ]


@pytest.mark.parametrize(
    ("ov", "base", "head", "match"),
    [
        ({"draft": False}, BASE, HEAD, "remote_pr_pin_mismatch"),
        ({"state": "closed"}, BASE, HEAD, "remote_pr_pin_mismatch"),
        ({}, MOVED, HEAD, "remote_ref_mismatch"),
        ({}, BASE, MOVED, "remote_ref_mismatch"),
    ],
)
async def test_find_rejects_invalid_state_and_moved_refs(ov, base, head, match) -> None:
    transport, _ = _transport(base=base, head=head, pulls=[_pr(**ov)])
    async with GitHubPRDelivery(PINS, transport=transport) as client:
        with pytest.raises(RemoteDeliveryError, match=match):
            await client.find()


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_streaming_rejects_oversize(method: str) -> None:
    stream = _Chunks()
    resp = httpx.Response(200 if method == "GET" else 201, stream=stream)
    transport, _ = _transport(**({"pulls_resp": resp} if method == "GET" else {"post": resp}))
    async with GitHubPRDelivery(PINS, transport=transport) as client:
        with pytest.raises(RemoteDeliveryError, match="remote_response_too_large"):
            await (client.find() if method == "GET" else client.create_once())
    assert stream.yielded == (MAX_RESPONSE_BYTES // (512 * 1024)) + 1


async def test_no_redirect_no_retry_no_token_leak() -> None:
    seen: list[str] = []

    def handle(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers["Authorization"])
        if req.method == "POST":
            raise httpx.ReadTimeout(f"timeout {SECRET}", request=req)
        return httpx.Response(302, headers={"Location": "https://evil.example/r"})

    async with GitHubPRDelivery(
        PINS, transport=httpx.MockTransport(handle), token=SECRET
    ) as client:
        with pytest.raises(RemoteDeliveryError, match="remote_read_unavailable"):
            await client.preflight()
        with pytest.raises(RemoteDeliveryError, match="remote_create_unconfirmed") as err:
            await client.create_once()
    assert seen == [f"Bearer {SECRET}", f"Bearer {SECRET}"] and SECRET not in str(err.value)
    assert err.value.__cause__ is None and err.value.__context__ is None


async def test_installed_factory_and_token_validation() -> None:
    async with GitHubPRDelivery.installed(PINS, token=SECRET) as live:
        assert isinstance(live._client._transport, httpx.AsyncHTTPTransport)
        assert live._client.follow_redirects is False and SECRET not in repr(live)
        assert live._client.headers["Authorization"] == f"Bearer {SECRET}"
    async with GitHubPRDelivery.installed(PINS, token="!" + "~" * 8191):
        pass
    for bad in ("", "a b", "a\tb", "a\nb", "a\x00b", "a\x7fb", "tôken", "x" * 8193, None):
        with pytest.raises(ValueError, match="invalid_remote_token"):
            GitHubPRDelivery.installed(PINS, token=bad)
    with pytest.raises(TypeError):
        GitHubPRDelivery.installed(PINS, token=SECRET, transport=None)


def _pub_pins(**overrides) -> PRDeliveryPins:
    target = PINS.target.model_copy(
        update={
            "branch": overrides.pop("branch", f"aeo/{UID}"),
            "base_commit": overrides.pop("base_commit", BASE),
        }
    )
    return PINS.model_copy(update={"target": target, **overrides})


def _pub_transport(*, repo=REPO, base=BASE, matching=None, pulls=()):
    calls: list[tuple[str, str]] = []
    branch = f"aeo/{UID}"
    match_path = f"{PATH}/git/matching-refs/heads/{branch}"

    def handle(req: httpx.Request) -> httpx.Response:
        assert req.method == "GET"
        calls.append((req.method, req.url.path))
        if req.url.path == PATH:
            return httpx.Response(200, json=repo)
        if req.url.path == f"{REFS}/main":
            return httpx.Response(
                200, json={"ref": "refs/heads/main", "object": {"type": "commit", "sha": base}}
            )
        if req.url.path == match_path:
            return matching if matching is not None else httpx.Response(200, json=[])
        if req.url.path == f"{PATH}/pulls":
            assert req.url.params["state"] == "all"
            assert req.url.params["head"] == f"fixture:{branch}"
            return httpx.Response(200, json=list(pulls))
        return httpx.Response(404)

    return httpx.MockTransport(handle), calls


async def test_preflight_publication_success() -> None:
    transport, calls = _pub_transport()
    async with GitHubPRDelivery(_pub_pins(), transport=transport) as client:
        assert await client.preflight_publication() is None
    assert calls == [
        ("GET", PATH),
        ("GET", f"{REFS}/main"),
        ("GET", f"{PATH}/git/matching-refs/heads/aeo/{UID}"),
        ("GET", f"{PATH}/pulls"),
    ]


@pytest.mark.parametrize(
    "overrides",
    [
        {"branch": "aeo/r1"},
        {"branch": f"aeo/{UID}/extra"},
        {"head_commit": "b" * 64},
        {"base_commit": "a" * 64},
    ],
)
async def test_preflight_publication_rejects_invalid_pins(overrides) -> None:
    transport, calls = _pub_transport()
    async with GitHubPRDelivery(_pub_pins(**overrides), transport=transport) as client:
        with pytest.raises(RemoteDeliveryError, match="remote_publication_scope_denied"):
            await client.preflight_publication()
    assert calls == []


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"repo": {"id": 9999, "full_name": "fixture/repo"}}, "remote_repository_mismatch"),
        ({"repo": {"id": 4242, "full_name": "other/repo"}}, "remote_repository_mismatch"),
        ({"base": MOVED}, "remote_ref_mismatch"),
        (
            {"matching": httpx.Response(200, json=[{"ref": f"refs/heads/aeo/{UID}"}])},
            "remote_ref_already_exists",
        ),
        (
            {"matching": httpx.Response(404, json={"message": "Not Found"})},
            "remote_read_unavailable",
        ),
        ({"matching": httpx.Response(500)}, "remote_read_unavailable"),
        (
            {
                "matching": httpx.Response(
                    200,
                    json=[],
                    headers={"Link": '<https://api.github.com/next?page=2>; rel="next"'},
                )
            },
            "invalid_remote_collection",
        ),
        ({"matching": httpx.Response(200, json={})}, "invalid_remote_collection"),
        ({"pulls": [_pr(state="closed")]}, "remote_branch_already_has_pr"),
    ],
)
async def test_preflight_publication_fails_closed(kwargs, match: str) -> None:
    transport, _ = _pub_transport(**kwargs)
    async with GitHubPRDelivery(_pub_pins(), transport=transport) as client:
        with pytest.raises(RemoteDeliveryError, match=match):
            await client.preflight_publication()
