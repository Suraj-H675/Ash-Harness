from __future__ import annotations

import base64
import hashlib
import json
import socket
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ash.providers.openai_chatgpt_auth import (
    CHATGPT_DYNAMIC_CLIENT_ID,
    CHATGPT_ISSUER,
    CHATGPT_REQUIRED_PLAN_SCOPE,
    CHATGPT_RESOURCE,
    ChatGPTAccount,
    ChatGPTAuthError,
    ChatGPTAuthManager,
    ChatGPTAuthSession,
    ChatGPTCredentialStore,
    ChatGPTDiscovery,
    ChatGPTHostStore,
    ChatGPTHTTPError,
    ChatGPTLoginRequired,
    _build_authorization_url,
    _receive_loopback_callback,
    validate_chatgpt_id_token,
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _account(
    *,
    access_token: str = "access-old",
    refresh_token: str = "refresh-old",
    expires_at: float | None = None,
) -> ChatGPTAccount:
    return ChatGPTAccount(
        client_id="oaiapp_test-client",
        subject="subject-1",
        email="user@example.com",
        issuer=CHATGPT_ISSUER,
        ext_agent_host_id="urn:uuid:00000000-0000-4000-8000-000000000001",
        id_token="id-token",
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="Bearer",
        scopes=(
            CHATGPT_REQUIRED_PLAN_SCOPE,
            "email",
            "offline_access",
            "openid",
            "profile",
            "resource.invoke",
        ),
        expires_at=time.time() + 3600 if expires_at is None else expires_at,
        earliest_refresh_at=0.0,
        saved_at=time.time(),
    )


def test_chatgpt_store_keeps_accounts_separate_and_serializes_refresh(
    tmp_path: Path,
) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials")
    first = _account()
    second = ChatGPTAccount(
        **{
            **first.__dict__,
            "client_id": "oaiapp_second-client",
            "subject": "subject-2",
            "email": "same@example.com",
        }
    )

    store.save(first)
    store.save(second, make_active=False)

    assert {account.client_id for account in store.list_accounts()} == {
        first.client_id,
        second.client_id,
    }
    assert store.active() == first
    assert store.claim_refresh(first.client_id, "lease-one", now=100.0) is True
    assert store.claim_refresh(first.client_id, "lease-two", now=101.0) is False

    replacement = _account(
        access_token="access-new",
        refresh_token="refresh-new",
        expires_at=time.time() + 3600,
    )
    assert (
        store.finish_refresh(
            client_id=first.client_id,
            lease_id="lease-one",
            expected_refresh_token="refresh-old",
            account=replacement,
        )
        is True
    )
    assert store.get(first.client_id) == replacement


@pytest.mark.asyncio
async def test_chatgpt_refresh_rotates_token_without_resending_scope(
    tmp_path: Path,
) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials")
    store.save(_account(expires_at=time.time() - 1))
    seen_form: dict[str, list[str]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_form
        seen_form = parse_qs(request.content.decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "access_token": "access-new",
                "refresh_token": "refresh-new",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": (
                    f"{CHATGPT_REQUIRED_PLAN_SCOPE} email offline_access "
                    "openid profile resource.invoke"
                ),
            },
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        token, issuer, subject = await ChatGPTAuthSession(
            store=store,
            http_client=client,
        ).access_token_with_identity()

    assert token == "access-new"
    assert issuer == CHATGPT_ISSUER
    assert subject == "subject-1"
    assert seen_form["grant_type"] == ["refresh_token"]
    assert seen_form["client_id"] == ["oaiapp_test-client"]
    assert seen_form["refresh_token"] == ["refresh-old"]
    assert seen_form["resource"] == [CHATGPT_RESOURCE]
    assert "scope" not in seen_form
    persisted = store.active()
    assert persisted is not None
    assert persisted.refresh_token == "refresh-new"


@pytest.mark.parametrize("first_failure", ["network", "server"])
@pytest.mark.asyncio
async def test_chatgpt_refresh_retries_transient_failure_with_same_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first_failure: str,
) -> None:
    from ash.providers import openai_chatgpt_auth as auth

    store = ChatGPTCredentialStore(tmp_path / "credentials")
    store.save(_account(expires_at=time.time() - 1))
    attempts = 0
    refresh_tokens: list[str] = []

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(auth.asyncio, "sleep", no_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        form = parse_qs(request.content.decode("utf-8"))
        refresh_tokens.append(form["refresh_token"][0])
        if attempts == 1:
            if first_failure == "network":
                raise httpx.ConnectError("temporary network failure", request=request)
            return httpx.Response(503, content=b"temporarily unavailable", request=request)
        return httpx.Response(
            200,
            json={
                "access_token": "access-new",
                "refresh_token": "refresh-new",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": f"{CHATGPT_REQUIRED_PLAN_SCOPE} openid offline_access",
            },
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        token = await ChatGPTAuthSession(store=store, http_client=client).access_token()

    assert token == "access-new"
    assert attempts == 2
    assert refresh_tokens == ["refresh-old", "refresh-old"]
    persisted = store.active()
    assert persisted is not None
    assert persisted.refresh_token == "refresh-new"


@pytest.mark.asyncio
async def test_terminal_refresh_error_keeps_registration_for_reauthorization(
    tmp_path: Path,
) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials")
    account = _account(expires_at=time.time() - 1)
    store.save(account)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant"},
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(ChatGPTLoginRequired, match=account.client_id):
            await ChatGPTAuthSession(store=store, http_client=client).access_token()

    persisted = store.active()
    assert persisted is not None
    assert persisted.client_id == account.client_id
    assert persisted.subject == account.subject
    assert persisted.access_token == ""
    assert persisted.refresh_token == ""
    assert persisted.id_token == ""


def test_authorization_url_requests_consent_only_when_explicitly_requested() -> None:
    discovery = ChatGPTDiscovery(
        issuer=CHATGPT_ISSUER,
        authorization_endpoint=f"{CHATGPT_ISSUER}/api/accounts/authorize",
        token_endpoint=f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
        jwks_uri=f"{CHATGPT_ISSUER}/.well-known/jwks.json",
        revocation_endpoint=f"{CHATGPT_ISSUER}/api/accounts/revoke",
    )
    account = _account()
    common = {
        "discovery": discovery,
        "client_id": account.client_id,
        "redirect_uri": "http://127.0.0.1:41000/auth/callback",
        "host_id": account.ext_agent_host_id,
        "state": "state",
        "nonce": "nonce",
        "challenge": "challenge",
        "account": account,
    }

    ordinary = parse_qs(
        urlsplit(_build_authorization_url(**common)).query
    )
    consent = parse_qs(
        urlsplit(
            _build_authorization_url(**common, request_consent=True)
        ).query
    )

    assert "prompt" not in ordinary
    assert consent["prompt"] == ["consent"]


@pytest.mark.asyncio
async def test_loopback_callback_rejects_duplicate_state_parameter() -> None:
    expected_state = "expected-state"

    def opener(authorization_url: str) -> bool:
        query = parse_qs(urlsplit(authorization_url).query)
        redirect = urlsplit(query["redirect_uri"][0])
        callback_query = urlencode(
            [
                ("state", expected_state),
                ("state", "attacker-state"),
                ("code", "code-1"),
            ]
        )
        request = (
            f"GET {redirect.path}?{callback_query} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{redirect.port}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(("127.0.0.1", int(redirect.port or 0)), timeout=2) as sock:
            sock.sendall(request)
            sock.recv(4096)
        return True

    with pytest.raises(ChatGPTAuthError, match="duplicate 'state'"):
        await _receive_loopback_callback(
            expected_state=expected_state,
            browser_opener=opener,
            build_url=lambda redirect_uri: (
                "https://auth.openai.com/api/accounts/authorize?"
                + urlencode(
                    {
                        "redirect_uri": redirect_uri,
                        "state": expected_state,
                    }
                )
            ),
            timeout_seconds=2,
        )


class _InertCallbackFuture:
    def __init__(self) -> None:
        self.value = None
        self.error = None

    def done(self) -> bool:
        return self.value is not None or self.error is not None

    def set_result(self, value) -> None:
        self.value = value

    def set_exception(self, error) -> None:
        self.error = error


def _run_inert_callback(coroutine):
    try:
        with pytest.raises(StopIteration) as completed:
            coroutine.send(None)
        return completed.value.value
    finally:
        coroutine.close()


def _inert_callback_transport(monkeypatch, request_for_url):
    from ash.providers import openai_chatgpt_auth as auth

    future = _InertCallbackFuture()
    state = SimpleNamespace(handler=None, response=b"", closed=False, writer_closed=False)

    async def read_request(_limit):
        return state.request

    def write(response):
        state.response += response

    async def drain():
        return None

    def close_writer():
        state.writer_closed = True

    async def wait_writer_closed():
        assert state.writer_closed

    def close_server():
        state.closed = True

    async def wait_server_closed():
        assert state.closed

    async def start_server(handler, *, host, port):
        assert (host, port) == ("127.0.0.1", 0)
        state.handler = handler
        return SimpleNamespace(
            sockets=(SimpleNamespace(getsockname=lambda: ("127.0.0.1", 41000)),),
            close=close_server,
            wait_closed=wait_server_closed,
        )

    async def to_thread(opener, url):
        state.request = request_for_url(url)
        if state.request is not None:
            await state.handler(
                SimpleNamespace(read=read_request),
                SimpleNamespace(
                    write=write,
                    drain=drain,
                    close=close_writer,
                    wait_closed=wait_writer_closed,
                ),
            )
        return opener(url)

    async def wait_for(value, timeout):
        assert timeout == (1 if value is future else 5)
        if value is not future:
            return await value
        if future.error is not None:
            raise future.error
        if not future.done():
            raise TimeoutError
        return future.value

    monkeypatch.setattr(
        auth,
        "asyncio",
        SimpleNamespace(
            get_running_loop=lambda: SimpleNamespace(create_future=lambda: future),
            start_server=start_server,
            to_thread=to_thread,
            wait_for=wait_for,
        ),
    )
    return state


@pytest.mark.parametrize(
    ("callback_request", "opened", "error", "http_status"),
    [
        pytest.param(
            b"GET /auth/callback?state=fixture&code=synthetic HTTP/1.1\r\n\r\n",
            False, None, b"200 OK", id="valid-before-refused-opener",
        ),
        pytest.param(
            b"GET /auth/callback?state=fixture&code=synthetic HTTP/1.1\r\n\r\n",
            True, None, b"200 OK", id="valid-before-successful-opener",
        ),
        pytest.param(
            b"GET /auth/callback?state=other&code=synthetic HTTP/1.1\r\n\r\n",
            False, "state mismatch", b"400 Bad Request", id="wrong-state",
        ),
        pytest.param(
            b"GET /auth/callback?state=fixture&error=access_denied HTTP/1.1\r\n\r\n",
            False, "authorization was not completed", b"400 Bad Request", id="refused-consent",
        ),
        pytest.param(
            b"not an HTTP callback\r\n\r\n",
            False, "callback request was invalid", b"400 Bad Request", id="malformed",
        ),
        pytest.param(
            b"GET /auth/callback?state=fixture HTTP/1.1\r\n\r\n",
            False, "did not include a code", b"400 Bad Request", id="missing-code",
        ),
        pytest.param(None, False, "could not open", b"", id="refused-opener-no-callback"),
        pytest.param(None, True, "timed out", b"", id="successful-opener-no-callback"),
    ],
)
def test_callback_received_before_opener_finishes(
    monkeypatch: pytest.MonkeyPatch,
    callback_request: bytes | None,
    opened: bool,
    error: str | None,
    http_status: bytes,
) -> None:
    state = _inert_callback_transport(monkeypatch, lambda _url: callback_request)
    receive = _receive_loopback_callback(
        expected_state="fixture",
        browser_opener=lambda _url: opened,
        build_url=lambda redirect_uri: redirect_uri,
        timeout_seconds=1,
    )
    if error:
        with pytest.raises(ChatGPTAuthError, match=error):
            _run_inert_callback(receive)
    else:
        callback, redirect_uri = _run_inert_callback(receive)
        assert callback == {"state": "fixture", "code": "synthetic"}
        assert redirect_uri == "http://127.0.0.1:41000/auth/callback"
        assert b"Ash received the browser callback" in state.response
        assert b"confirm sign-in" in state.response
        assert b"sign-in completed" not in state.response

    assert state.closed
    if http_status:
        assert state.response.startswith(b"HTTP/1.1 " + http_status)
        assert state.writer_closed
    else:
        assert state.response == b""


def test_opener_exception_without_callback_preserves_error_and_closes_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _inert_callback_transport(monkeypatch, lambda _url: None)
    failure = OSError("inert opener failed")

    def opener(_url):
        raise failure

    with pytest.raises(OSError) as caught:
        _run_inert_callback(
            _receive_loopback_callback(
                expected_state="fixture", browser_opener=opener,
                build_url=lambda redirect_uri: redirect_uri, timeout_seconds=1,
            )
        )

    assert caught.value is failure
    assert state.closed and state.response == b""


@pytest.mark.parametrize("accepted", [True, False], ids=["valid", "invalid"])
def test_callback_then_opener_refusal_exchanges_only_a_valid_code_once(
    monkeypatch: pytest.MonkeyPatch,
    accepted: bool,
) -> None:
    from ash.providers import openai_chatgpt_auth as auth

    client = object()
    client_id = "oaiapp_ordering-fixture"
    discovery = SimpleNamespace(authorization_endpoint="inert-authorizer", token_endpoint="inert-exchange")
    account = SimpleNamespace(client_id=client_id, subject="fixture-subject", plan_enabled=True)
    queries = []
    exchanges = []
    validations = []
    saves = []

    def request_for_url(url):
        query = parse_qs(urlsplit(url).query)
        queries.append(query)
        callback_query = urlencode({
            "state": query["state"][0] if accepted else "wrong-state",
            "code": "synthetic",
            "client_id": client_id,
        })
        return f"GET /auth/callback?{callback_query} HTTP/1.1\r\n\r\n".encode()

    async def discover(candidate):
        assert candidate is client
        return discovery

    async def exchange(candidate, method, url, *, label, data):
        assert candidate is client and (method, url) == ("POST", "inert-exchange")
        assert label == "ChatGPT authorization-code exchange"
        assert data["grant_type"] == "authorization_code" and data["code"] == "synthetic"
        assert data["client_id"] == client_id
        assert data["redirect_uri"] == queries[0]["redirect_uri"][0]
        assert _b64url(hashlib.sha256(data["code_verifier"].encode("ascii")).digest()) == (
            queries[0]["code_challenge"][0]
        )
        exchanges.append(data)
        return {"id_token": "inert-id-token"}

    async def validate(token, *, nonce, client_id, discovery, http_client):
        assert token == "inert-id-token" and client_id == account.client_id
        assert nonce == queries[0]["nonce"][0] and http_client is client
        validations.append(discovery)
        return {"sub": account.subject}

    state = _inert_callback_transport(monkeypatch, request_for_url)
    monkeypatch.setattr(auth, "discover_chatgpt_oauth", discover)
    monkeypatch.setattr(auth, "_request_json", exchange)
    monkeypatch.setattr(auth, "validate_chatgpt_id_token", validate)
    monkeypatch.setattr(auth, "_account_from_token_payload", lambda *_args, **_kwargs: account)
    manager = ChatGPTAuthManager(
        store=SimpleNamespace(save=lambda saved, *, make_active: saves.append((saved, make_active))),
        host_store=SimpleNamespace(get_or_create=lambda: "fixture-host"),
        http_client=client,
        browser_opener=lambda _url: False,
    )
    if accepted:
        assert _run_inert_callback(manager.login(timeout_seconds=1)) is account
    else:
        with pytest.raises(ChatGPTAuthError, match="state mismatch"):
            _run_inert_callback(manager.login(timeout_seconds=1))
    assert len(queries) == 1 and state.closed
    assert len(exchanges) == int(accepted)
    assert validations == ([discovery] if accepted else [])
    assert saves == ([(account, True)] if accepted else [])



@pytest.mark.asyncio
async def test_id_token_validation_checks_signature_nonce_issuer_and_audience() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private_key.public_key().public_numbers()
    client_id = "oaiapp_verified-client"
    nonce = "expected-nonce"
    now = int(time.time())
    header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
    payload = {
        "iss": CHATGPT_ISSUER,
        "aud": client_id,
        "sub": "verified-subject",
        "email": "verified@example.com",
        "nonce": nonce,
        "iat": now,
        "nbf": now - 1,
        "exp": now + 3600,
    }
    head = _b64url(json.dumps(header, separators=(",", ":")).encode())
    body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}".encode("ascii")
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    token = f"{head}.{body}.{_b64url(signature)}"
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "test-key",
                "alg": "RS256",
                "n": _b64url(
                    public.n.to_bytes((public.n.bit_length() + 7) // 8, "big")
                ),
                "e": _b64url(
                    public.e.to_bytes((public.e.bit_length() + 7) // 8, "big")
                ),
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=jwks, request=request)

    discovery = ChatGPTDiscovery(
        issuer=CHATGPT_ISSUER,
        authorization_endpoint=f"{CHATGPT_ISSUER}/api/accounts/authorize",
        token_endpoint=f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
        jwks_uri=f"{CHATGPT_ISSUER}/.well-known/jwks.json",
        revocation_endpoint=f"{CHATGPT_ISSUER}/api/accounts/revoke",
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        validated = await validate_chatgpt_id_token(
            token,
            client_id=client_id,
            nonce=nonce,
            discovery=discovery,
            http_client=client,
            now=float(now),
        )
        with pytest.raises(ChatGPTAuthError, match="nonce mismatch"):
            await validate_chatgpt_id_token(
                token,
                client_id=client_id,
                nonce="wrong-nonce",
                discovery=discovery,
                http_client=client,
                now=float(now),
            )

    assert validated["sub"] == "verified-subject"

    without_iat = dict(payload)
    without_iat.pop("iat")
    missing_body = _b64url(
        json.dumps(without_iat, separators=(",", ":")).encode()
    )
    missing_input = f"{head}.{missing_body}".encode("ascii")
    missing_signature = private_key.sign(
        missing_input,
        padding.PKCS1v15(),
        hashes.SHA256(),
    )
    missing_token = f"{head}.{missing_body}.{_b64url(missing_signature)}"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(ChatGPTAuthError, match="issued-at"):
            await validate_chatgpt_id_token(
                missing_token,
                client_id=client_id,
                nonce=nonce,
                discovery=discovery,
                http_client=client,
                now=float(now),
            )


@pytest.mark.asyncio
async def test_id_token_multiple_audiences_require_matching_authorized_party() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = private_key.public_key().public_numbers()
    client_id = "oaiapp_verified-client"
    nonce = "expected-nonce"
    now = int(time.time())
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "test-key",
                "alg": "RS256",
                "n": _b64url(
                    public.n.to_bytes((public.n.bit_length() + 7) // 8, "big")
                ),
                "e": _b64url(
                    public.e.to_bytes((public.e.bit_length() + 7) // 8, "big")
                ),
            }
        ]
    }
    discovery = ChatGPTDiscovery(
        issuer=CHATGPT_ISSUER,
        authorization_endpoint=f"{CHATGPT_ISSUER}/api/accounts/authorize",
        token_endpoint=f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
        jwks_uri=f"{CHATGPT_ISSUER}/.well-known/jwks.json",
        revocation_endpoint=f"{CHATGPT_ISSUER}/api/accounts/revoke",
    )

    def token(azp: str | None) -> str:
        header = {"alg": "RS256", "kid": "test-key", "typ": "JWT"}
        payload = {
            "iss": CHATGPT_ISSUER,
            "aud": [client_id, "another-audience"],
            "sub": "verified-subject",
            "nonce": nonce,
            "iat": now,
            "exp": now + 3600,
        }
        if azp is not None:
            payload["azp"] = azp
        head = _b64url(json.dumps(header, separators=(",", ":")).encode())
        body = _b64url(json.dumps(payload, separators=(",", ":")).encode())
        signing_input = f"{head}.{body}".encode("ascii")
        signature = private_key.sign(
            signing_input,
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return f"{head}.{body}.{_b64url(signature)}"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=jwks, request=request)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=False,
    ) as client:
        with pytest.raises(ChatGPTAuthError, match="authorized party"):
            await validate_chatgpt_id_token(
                token(None),
                client_id=client_id,
                nonce=nonce,
                discovery=discovery,
                http_client=client,
                now=float(now),
            )
        with pytest.raises(ChatGPTAuthError, match="authorized-party mismatch"):
            await validate_chatgpt_id_token(
                token("wrong-client"),
                client_id=client_id,
                nonce=nonce,
                discovery=discovery,
                http_client=client,
                now=float(now),
            )
        validated = await validate_chatgpt_id_token(
            token(client_id),
            client_id=client_id,
            nonce=nonce,
            discovery=discovery,
            http_client=client,
            now=float(now),
        )

    assert validated["azp"] == client_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("use_saved", "plan_enabled", "errors", "expected_authorizers"),
    [
        pytest.param(False, True, (), (CHATGPT_DYNAMIC_CLIENT_ID,), id="fresh-success"),
        pytest.param(False, False, (), (CHATGPT_DYNAMIC_CLIENT_ID,), id="plan-not-granted"),
        pytest.param(True, True, (), ("oaiapp_fixture",), id="reauthorization-success"),
        pytest.param(
            False, True, ("access_denied",), (CHATGPT_DYNAMIC_CLIENT_ID,),
            id="unrelated-exchange-error",
        ),
        pytest.param(
            True, True, ("invalid_grant",), ("oaiapp_fixture",), id="saved-client-no-retry",
        ),
        pytest.param(
            False, True, ("invalid_grant", "invalid_grant"),
            (CHATGPT_DYNAMIC_CLIENT_ID, "oaiapp_fixture"), id="dynamic-retry-exhausted",
        ),
    ],
)
async def test_login_stops_after_success_and_retries_only_dynamic_invalid_grant(
    monkeypatch: pytest.MonkeyPatch,
    use_saved: bool,
    plan_enabled: bool,
    errors: tuple[str, ...],
    expected_authorizers: tuple[str, ...],
) -> None:
    from ash.providers import openai_chatgpt_auth as auth

    client_id = "oaiapp_fixture"
    inert_client = object()
    existing = SimpleNamespace(
        client_id=client_id, subject="fixture", email="", id_token="",
        signed_in=True, plan_enabled=True,
    )
    authorizers: list[str] = []
    exchanges: list[str] = []
    validated: list[str] = []
    saved: list[tuple[object, bool]] = []
    store = SimpleNamespace(
        get=lambda key: existing if key == client_id else None,
        save=lambda account, *, make_active: saved.append((account, make_active)),
    )

    def browser_opener(url: str) -> bool:
        authorizers.append(parse_qs(urlsplit(url).query)["client_id"][0])
        return True

    async def discover(client):
        assert client is inert_client
        return SimpleNamespace(
            authorization_endpoint="inert-authorizer",
            token_endpoint="inert-exchange",
        )

    async def receive_callback(*, browser_opener, build_url, **_kwargs):
        assert browser_opener(build_url("inert-callback"))
        return {"code": "", "client_id": client_id}, "inert-callback"

    async def request_json(client, method, url, *, data, **_kwargs):
        assert client is inert_client and (method, url) == ("POST", "inert-exchange")
        assert data["code"] == ""
        index = len(exchanges)
        exchanges.append(data["client_id"])
        if index < len(errors):
            raise ChatGPTHTTPError(
                "inert exchange error", status_code=400, code=errors[index],
            )
        return {}

    async def validate_id_token(_unused, *, client_id, http_client, **_kwargs):
        assert http_client is inert_client
        validated.append(client_id)
        return {"sub": "fixture"}

    def account_from_payload(_unused, *, client_id, **_kwargs):
        return SimpleNamespace(client_id=client_id, subject="fixture", plan_enabled=plan_enabled)

    monkeypatch.setattr(auth, "discover_chatgpt_oauth", discover)
    monkeypatch.setattr(auth, "_receive_loopback_callback", receive_callback)
    monkeypatch.setattr(auth, "_request_json", request_json)
    monkeypatch.setattr(auth, "validate_chatgpt_id_token", validate_id_token)
    monkeypatch.setattr(auth, "_account_from_token_payload", account_from_payload)
    manager = ChatGPTAuthManager(
        store=store, host_store=SimpleNamespace(get_or_create=lambda: "fixture-host"),
        http_client=inert_client, browser_opener=browser_opener,
    )

    if errors:
        with pytest.raises(ChatGPTHTTPError) as failure:
            await manager.login(client_id=client_id if use_saved else None)
        assert failure.value.code == errors[-1]
        assert saved == [] and validated == []
    else:
        result = await manager.login(client_id=client_id if use_saved else None)
        assert result.client_id == client_id
        assert saved == [(result, plan_enabled)]
    assert tuple(authorizers) == expected_authorizers
    assert exchanges == [client_id] * len(expected_authorizers)
    if not errors:
        assert validated == [client_id]


@pytest.mark.asyncio
async def test_dynamic_registration_invalid_grant_retries_with_issued_client_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.providers import openai_chatgpt_auth as auth

    store = ChatGPTCredentialStore(tmp_path / "credentials")
    host_store = ChatGPTHostStore(tmp_path / "host")
    issued_client_id = "oaiapp_retry-client"
    authorization_client_ids: list[str] = []
    exchange_client_ids: list[str] = []
    callback_count = 0
    exchange_count = 0
    discovery = ChatGPTDiscovery(
        issuer=CHATGPT_ISSUER,
        authorization_endpoint=f"{CHATGPT_ISSUER}/api/accounts/authorize",
        token_endpoint=f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
        jwks_uri=f"{CHATGPT_ISSUER}/.well-known/jwks.json",
        revocation_endpoint=f"{CHATGPT_ISSUER}/api/accounts/revoke",
    )

    async def discover(_client):
        return discovery

    async def receive_callback(
        *,
        expected_state,
        browser_opener,
        build_url,
        timeout_seconds,
    ):
        nonlocal callback_count
        del expected_state, browser_opener, timeout_seconds
        callback_count += 1
        redirect_uri = f"http://127.0.0.1:{41000 + callback_count}/auth/callback"
        query = parse_qs(build_url(redirect_uri).split("?", 1)[1])
        authorization_client_ids.append(query["client_id"][0])
        callback = {"code": f"code-{callback_count}"}
        if callback_count == 1:
            callback["client_id"] = issued_client_id
        return callback, redirect_uri

    async def request_json(_client, method, url, *, label, data=None, headers=None):
        nonlocal exchange_count
        del method, url, label, headers
        exchange_count += 1
        assert data is not None
        exchange_client_ids.append(data["client_id"])
        if exchange_count == 1:
            raise ChatGPTHTTPError(
                "authorization exchange failed",
                status_code=400,
                code="invalid_grant",
            )
        return {
            "access_token": "access-final",
            "refresh_token": "refresh-final",
            "id_token": "id-final",
            "token_type": "Bearer",
            "expires_in": 3600,
            "scope": f"{CHATGPT_REQUIRED_PLAN_SCOPE} openid offline_access",
        }

    async def validate_id_token(
        token,
        *,
        client_id,
        nonce,
        discovery,
        http_client,
        now=None,
    ):
        del token, nonce, discovery, http_client, now
        assert client_id == issued_client_id
        return {"sub": "subject-retry", "email": "retry@example.com"}

    monkeypatch.setattr(auth, "discover_chatgpt_oauth", discover)
    monkeypatch.setattr(auth, "_receive_loopback_callback", receive_callback)
    monkeypatch.setattr(auth, "_request_json", request_json)
    monkeypatch.setattr(auth, "validate_chatgpt_id_token", validate_id_token)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, request=request)
        )
    ) as client:
        account = await ChatGPTAuthManager(
            store=store,
            host_store=host_store,
            http_client=client,
            browser_opener=lambda _url: True,
        ).login()

    assert authorization_client_ids == [CHATGPT_DYNAMIC_CLIENT_ID, issued_client_id]
    assert exchange_client_ids == [issued_client_id, issued_client_id]
    assert account.client_id == issued_client_id
    assert account.subject == "subject-retry"
    assert store.active() == account


@pytest.mark.asyncio
async def test_logout_serializes_with_refresh_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ash.providers import openai_chatgpt_auth as auth

    account = _account()
    events: list[str] = []

    class Store:
        def active(self):
            return account

        def claim_refresh(self, client_id, lease_id, *, now):
            del client_id, lease_id, now
            events.append("claim")
            return True

        def get(self, client_id):
            del client_id
            events.append("get")
            return account

        def clear_tokens(self, client_id):
            del client_id
            events.append("clear")
            return ChatGPTAccount(
                **{
                    **account.__dict__,
                    "id_token": "",
                    "access_token": "",
                    "refresh_token": "",
                }
            )

        def release_refresh(self, client_id, lease_id):
            del client_id, lease_id
            events.append("release")

    async def discover(_client):
        return ChatGPTDiscovery(
            issuer=CHATGPT_ISSUER,
            authorization_endpoint=f"{CHATGPT_ISSUER}/api/accounts/authorize",
            token_endpoint=f"{CHATGPT_ISSUER}/api/accounts/oauth/token",
            jwks_uri=f"{CHATGPT_ISSUER}/.well-known/jwks.json",
            revocation_endpoint=f"{CHATGPT_ISSUER}/api/accounts/revoke",
        )

    async def revoke(_client, _endpoint, revoked_account):
        assert revoked_account is account
        events.append("revoke")
        return True

    monkeypatch.setattr(auth, "discover_chatgpt_oauth", discover)
    monkeypatch.setattr(auth, "_revoke_refresh_token", revoke)
    async with httpx.AsyncClient() as client:
        cleared, confirmed = await ChatGPTAuthManager(
            store=Store(),  # type: ignore[arg-type]
            http_client=client,
        ).logout()

    assert confirmed is True
    assert cleared is not None
    assert cleared.signed_in is False
    assert events == ["claim", "get", "revoke", "clear", "release"]


@pytest.mark.asyncio
async def test_concurrent_refresh_registration_replacement_never_misattributes_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ChatGPTCredentialStore(tmp_path / "credentials")
    original = _account(expires_at=time.time() - 1)
    replacement = ChatGPTAccount(
        **{
            **original.__dict__,
            "subject": "different-verified-subject",
            "access_token": "different-subject-access-token",
            "refresh_token": "different-subject-refresh-token",
            "expires_at": time.time() + 3600,
        }
    )
    store.save(original)

    def competing_refresh(_client_id: str, _lease_id: str, *, now: float) -> bool:
        del now
        store.save(replacement)
        return False

    monkeypatch.setattr(store, "claim_refresh", competing_refresh)
    token, issuer, subject = await ChatGPTAuthSession(
        store=store,
    ).access_token_with_identity()
    assert token == replacement.access_token
    assert issuer == replacement.issuer
    assert subject == replacement.subject
