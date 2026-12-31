import time

import pytest

import ash.core.redaction as redaction_module
from ash.core.redaction import (
    LONG_TOKEN_WITHHELD_MARKER,
    StreamingRedactor,
    find_secret_candidates,
    redact_text,
    redact_url,
    redact_value,
)
from ash.core.secret_middleware import SecretRedactionMiddleware
from ash.tools.base import ToolResult


def test_redaction_handles_common_secret_shapes() -> None:
    assert "supersecretvalue" not in redact_text("token=supersecretvalue")
    assert redact_value({"api_key": "sk-example-secret-12345"}) == {
        "api_key": "[REDACTED]"
    }


def test_redaction_handles_long_unbroken_text_without_quadratic_delay() -> None:
    value = "x" * 16_384
    started = time.perf_counter()

    rendered = redact_text(value)

    elapsed = time.perf_counter() - started
    assert rendered == value
    assert elapsed < 1.0


@pytest.mark.parametrize(
    ("value", "marker"),
    [
        ("OPENAI_API_KEY=compound-assignment-secret", "compound-assignment-secret"),
        (
            'payload={"service_password": "compound-quoted-secret"}',
            "compound-quoted-secret",
        ),
        (
            r'payload={\"service_auth_token\": \"compound-escaped-secret\"}',
            "compound-escaped-secret",
        ),
    ],
)
def test_redaction_catches_compound_assignment_field_names(
    value: str,
    marker: str,
) -> None:
    assert marker not in redact_text(value)


def test_secret_candidate_scan_handles_long_delimited_nonsecret_text_quickly() -> None:
    value = "x-" * 8_192
    started = time.perf_counter()

    findings = find_secret_candidates(value)

    elapsed = time.perf_counter() - started
    assert findings == ()
    assert elapsed < 1.0


def test_streaming_redactor_handles_long_delimited_text_quickly() -> None:
    value = "x-" * 4_096
    redactor = StreamingRedactor(max_token_characters=8_193)
    started = time.perf_counter()

    emitted = redactor.feed(value)

    elapsed = time.perf_counter() - started
    assert emitted == ""
    assert elapsed < 1.0


@pytest.mark.parametrize(
    "provider_key",
    [
        "sk-or-v1-" + "a" * 64,
        "xai-" + "a" * 80,
        "csk-" + "a" * 40,
        "csk_" + "b" * 40,
    ],
)
def test_redaction_handles_bare_provider_api_keys(provider_key: str) -> None:
    rendered = redact_text(f"provider echoed {provider_key}")

    assert provider_key not in rendered
    assert "[REDACTED]" in rendered
    findings = find_secret_candidates(f"provider echoed {provider_key}")
    assert [(item.kind, item.line_number) for item in findings] == [
        ("provider API key", 1)
    ]


@pytest.mark.parametrize(
    ("kind", "secret"),
    [
        ("GitHub token", "ghp_" + "A" * 36),
        ("GitHub token", "github_pat_" + "A" * 48),
        ("Slack token", "xoxb-" + "A" * 24),
        ("Stripe live key", "sk_live_" + "A" * 24),
    ],
)
def test_redaction_covers_scanner_recognized_bearer_secrets(
    kind: str,
    secret: str,
) -> None:
    value = f"tool output contained {secret}"

    assert [(item.kind, item.line_number) for item in find_secret_candidates(value)] == [
        (kind, 1)
    ]
    rendered = redact_text(value)

    assert secret not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.parametrize(
    ("header", "safe_prefix"),
    [
        ("Authorization: Basic dXNlcjpwYXNz", "Authorization: Basic "),
        ("Authorization: Bearer bearer-secret-value", "Authorization: Bearer "),
        (
            "Proxy-Authorization: Basic proxy-secret-value",
            "Proxy-Authorization: Basic ",
        ),
        ("Cookie: session=secret-value; theme=dark", "Cookie: "),
        ("Set-Cookie: session=secret-value; Path=/", "Set-Cookie: "),
    ],
)
def test_redaction_handles_sensitive_headers(header: str, safe_prefix: str) -> None:
    rendered = redact_text(header)

    assert rendered.startswith(safe_prefix)
    assert "secret-value" not in rendered
    assert "dXNlcjpwYXNz" not in rendered
    assert "bearer-secret-value" not in rendered
    assert "proxy-secret-value" not in rendered
    assert rendered.endswith("[REDACTED]")


@pytest.mark.parametrize(
    ("assignment", "marker"),
    [
        ('password="synthetic quoted marker"', "synthetic quoted marker"),
        ("password='synthetic quoted marker'", "synthetic quoted marker"),
        ("password=synthetic-unquoted-marker", "synthetic-unquoted-marker"),
    ],
)
def test_redaction_removes_complete_assigned_secret_values(
    assignment: str, marker: str
) -> None:
    rendered = redact_text(f"before {assignment} after")

    assert marker not in rendered
    assert rendered.endswith(" after")
    assert "[REDACTED]" in rendered


@pytest.mark.asyncio
async def test_tool_result_redaction() -> None:
    result = ToolResult(
        success=True,
        output="Authorization: Bearer abcdefghijklmnopqrstuvwxyz",
        error="password=hunter2-secret",
    )
    await SecretRedactionMiddleware().after_tool("run_command", {}, result)
    assert "abcdefghijklmnopqrstuvwxyz" not in result.output
    assert "hunter2-secret" not in (result.error or "")


@pytest.mark.asyncio
async def test_tool_result_redaction_covers_structured_side_channels() -> None:
    signed_marker = "signed-citation-marker"
    provider_secret = "sk-proj-" + "A" * 32
    opaque_image_data = f"opaque-{provider_secret}"
    result = ToolResult(
        success=True,
        output="ok",
        diagnostics=[
            {
                "message": f"token={provider_secret}",
                "path": "src/example.py",
            }
        ],
        citations=[
            {
                "title": f"token={provider_secret}",
                "url": (
                    "https://storage.example/object?"
                    f"X-Amz-Signature={signed_marker}&view=complete"
                ),
            }
        ],
        images=[
            {
                "path": f"preview?token={provider_secret}",
                "media_type": "image/png",
                "sha256": "abc",
            }
        ],
        image_blocks=[
            {
                "type": "image",
                "media_type": f"image/png?token={provider_secret}",
                "data": opaque_image_data,
            }
        ],
    )

    await SecretRedactionMiddleware().after_tool("web_search", {}, result)

    rendered = repr(
        {
            "diagnostics": result.diagnostics,
            "citations": result.citations,
            "images": result.images,
            "image_blocks": [
                {key: value for key, value in block.items() if key != "data"}
                for block in result.image_blocks
            ],
        }
    )
    assert provider_secret not in rendered
    assert signed_marker not in rendered
    assert "view=complete" in result.citations[0]["url"]
    assert result.image_blocks[0]["data"] == opaque_image_data


def test_streaming_redactor_retains_chunk_split_secrets() -> None:
    redactor = StreamingRedactor()

    assert redactor.feed("progress token=super") == "progress "
    emitted = redactor.feed("secretvalue\nnext")
    tail = redactor.finish()

    assert "supersecretvalue" not in emitted
    assert "[REDACTED]" in emitted
    assert tail == "next"


@pytest.mark.parametrize(
    ("value", "secret"),
    [
        ("foobar-secret: synthetic-marker-unquoted\n", "synthetic-marker-unquoted"),
        ("password: synthetic-marker-plain\n", "synthetic-marker-plain"),
        ("OPENAI_API_KEY = synthetic-marker-assignment\n", "synthetic-marker-assignment"),
    ],
)
def test_streaming_redactor_withholds_unquoted_assignment_values_across_chunks(
    value: str, secret: str
) -> None:
    for split in range(len(value) + 1):
        redactor = StreamingRedactor()
        emitted = (
            redactor.feed(value[:split])
            + redactor.feed(value[split:])
            + redactor.finish()
        )
        assert secret not in emitted
        assert "[REDACTED]" in emitted


def test_redaction_removes_private_key_blocks() -> None:
    marker = "SYNTHETIC_PRIVATE_KEY_BODY_MARKER"
    value = (
        "before\n"
        "-----BEGIN PRIVATE KEY-----\n"
        f"{marker}\n"
        "-----END PRIVATE KEY-----\n"
        "after\n"
    )

    rendered = redact_text(value)

    assert marker not in rendered
    assert "-----BEGIN PRIVATE KEY-----" not in rendered
    assert "-----END PRIVATE KEY-----" not in rendered
    assert "[REDACTED]" in rendered
    assert rendered.startswith("before\n")
    assert rendered.endswith("\nafter\n")


def test_streaming_redactor_never_emits_chunk_split_private_key() -> None:
    marker = "SYNTHETIC_PRIVATE_KEY_BODY_MARKER"
    value = (
        "before\n"
        "-----BEGIN PRIVATE KEY-----\n"
        f"{marker}\n"
        "-----END PRIVATE KEY-----\n"
        "after\n"
    )

    for split in range(len(value) + 1):
        redactor = StreamingRedactor()
        emitted = (
            redactor.feed(value[:split])
            + redactor.feed(value[split:])
            + redactor.finish()
        )

        assert marker not in emitted
        assert "-----BEGIN PRIVATE KEY-----" not in emitted
        assert "-----END PRIVATE KEY-----" not in emitted
        assert "[REDACTED]" in emitted
        assert emitted.startswith("before\n")
        assert emitted.endswith("after\n")


def test_streaming_redactor_never_emits_chunk_split_quoted_secret() -> None:
    marker = "synthetic quoted marker"

    for quote in ('"', "'"):
        value = f"prefix password={quote}{marker}{quote} suffix\n"
        for split in range(len(value) + 1):
            redactor = StreamingRedactor()
            emitted = (
                redactor.feed(value[:split])
                + redactor.feed(value[split:])
                + redactor.finish()
            )

            assert marker not in emitted
            assert f"password={quote}[REDACTED]{quote}" in emitted
            assert emitted.endswith(" suffix\n")


@pytest.mark.parametrize(
    "value",
    [
        "Authorization: Basic dXNlcjpwYXNz\nnext\n",
        "Authorization: Bearer bearer-secret-value\nnext\n",
        "Proxy-Authorization: Basic proxy-secret-value\nnext\n",
        "Cookie: session=secret-value; theme=dark\nnext\n",
        "Set-Cookie: session=secret-value; Path=/\nnext\n",
    ],
)
def test_streaming_redactor_never_emits_chunk_split_sensitive_headers(
    value: str,
) -> None:
    secrets = (
        "dXNlcjpwYXNz",
        "bearer-secret-value",
        "proxy-secret-value",
        "secret-value",
    )
    for split in range(len(value) + 1):
        redactor = StreamingRedactor()
        emitted = (
            redactor.feed(value[:split])
            + redactor.feed(value[split:])
            + redactor.finish()
        )

        assert all(secret not in emitted for secret in secrets)
        assert "[REDACTED]" in emitted
        assert emitted.endswith("next\n")


def test_structured_redaction_preserves_usage_types_and_redacts_credentials() -> None:
    value = {
        "prompt_tokens": 12,
        "completion_tokens": 4,
        "cache_read_tokens": 3,
        "total_tokens": 19,
        "max_tokens": 100,
        "nested": {
            "access_token": "access-secret",
            "password": "password-secret",
            "description": "api_key=description-secret-value",
        },
    }

    rendered = redact_value(value)

    assert rendered["prompt_tokens"] == 12
    assert rendered["completion_tokens"] == 4
    assert rendered["cache_read_tokens"] == 3
    assert rendered["total_tokens"] == 19
    assert rendered["max_tokens"] == 100
    assert rendered["nested"] == {
        "access_token": "[REDACTED]",
        "password": "[REDACTED]",
        "description": "api_key=[REDACTED]",
    }


def test_structured_redaction_redacts_signed_url_credentials() -> None:
    value = {
        "url": (
            "https://storage.example/object?"
            "X-Amz-Credential=aws-credential&X-Amz-Signature=aws-signature&"
            "X-Goog-Credential=google-credential&X-Goog-Signature=google-signature&"
            "sig=azure-signature&view=complete"
        )
    }

    rendered = redact_value(value)
    rendered_url = rendered["url"]

    for secret in (
        "aws-credential",
        "aws-signature",
        "google-credential",
        "google-signature",
        "azure-signature",
    ):
        assert secret not in rendered_url
    assert "X-Amz-Credential=[REDACTED]" in rendered_url
    assert "X-Amz-Signature=[REDACTED]" in rendered_url
    assert "X-Goog-Credential=[REDACTED]" in rendered_url
    assert "X-Goog-Signature=[REDACTED]" in rendered_url
    assert "sig=[REDACTED]" in rendered_url
    assert "view=complete" in rendered_url


def test_url_redaction_handles_literal_semicolon_without_decoding_delimiters() -> None:
    literal = redact_url(
        "https://storage.example/object?view=complete;sig=semicolon-marker"
    )
    encoded = redact_url(
        "https://storage.example/object?view=complete%3Bsig%3Dencoded-marker"
    )

    assert "semicolon-marker" not in literal
    assert "sig=[REDACTED]" in literal
    assert "view=complete" in literal
    assert "encoded-marker" in encoded
    assert "sig=[REDACTED]" not in encoded


@pytest.mark.parametrize(
    "url",
    [
        "https://example.test/?pass=pass-secret",
        "https://example.test/?passwd=passwd-secret",
        "https://example.test/?private_key=private-key-secret",
        "https://example.test/?client%5Fse%E2%80%8Bcret=zero-width-secret",
        "https://example.test/?client_se+cret=plus-secret",
    ],
)
def test_url_redaction_normalizes_sensitive_query_field_names(url: str) -> None:
    rendered = redact_url(url)

    assert "secret" not in rendered
    assert "[REDACTED]" in rendered


def test_url_redaction_handles_encoded_oauth_fragment() -> None:
    rendered = redact_url(
        "https://example.test/#"
        "access_token%3Dencoded-fragment-secret%26state%3Dstate-secret"
    )

    assert "encoded-fragment-secret" not in rendered
    assert "state-secret" not in rendered
    assert "access_token=[REDACTED]" in rendered
    assert "state=[REDACTED]" in rendered


def test_url_redaction_redacts_nested_signed_url_query_value() -> None:
    rendered = redact_url(
        "https://example.test/?redirect="
        "https%3A%2F%2Fstorage.example%2F%3F"
        "X-Amz-Signature%3Dnested-signature-marker"
    )

    assert "nested-signature-marker" not in rendered
    assert "X-Amz-Signature%3D[REDACTED]" in rendered


def test_url_redaction_handles_double_encoded_oauth_fragment() -> None:
    rendered = redact_url(
        "https://example.test/#access_token%253Ddouble-fragment-marker"
    )

    assert "double-fragment-marker" not in rendered
    assert "access_token=[REDACTED]" in rendered


def test_url_redaction_fails_closed_for_malformed_signed_url() -> None:
    rendered = redact_url(
        "https://[bad/?X-Amz-Signature=malformed-signature-marker&view=complete"
    )

    assert "malformed-signature-marker" not in rendered
    assert "X-Amz-Signature=[REDACTED]" in rendered
    assert "view=complete" in rendered


def test_text_redaction_fails_closed_for_malformed_signed_url() -> None:
    rendered = redaction_module.redact_urls_in_text(
        "request failed at "
        "https://[bad/?sig=malformed-text-marker&view=complete"
    )

    assert "malformed-text-marker" not in rendered
    assert "sig=[REDACTED]" in rendered
    assert "view=complete" in rendered


def test_structured_redaction_handles_protocol_relative_url_userinfo() -> None:
    rendered = redact_value(
        {"url": "//user:password@example.test/cb?code=oauth-code&view=complete"}
    )

    assert rendered == {
        "url": "//example.test/cb?code=[REDACTED]&view=complete"
    }


@pytest.mark.parametrize(
    "value",
    [
        " https://example.test/?sig=leading-marker",
        '"https://example.test/?sig=quoted-marker"',
    ],
)
def test_structured_redaction_finds_urls_with_surrounding_text(value: str) -> None:
    rendered = redact_value({"value": value})["value"]

    assert "marker" not in rendered
    assert "sig=[REDACTED]" in rendered


def test_text_redaction_handles_json_escaped_url() -> None:
    rendered = redaction_module.redact_urls_in_text(
        r'failed for https:\/\/example.test\/?sig=escaped-marker'
    )

    assert "escaped-marker" not in rendered
    assert r"sig=[REDACTED]" in rendered
    assert r"https:\/\/example.test\/" in rendered


@pytest.mark.parametrize(
    "field",
    ["sig[]", "sig[0]", "sig.v4", "signature.v2"],
)
def test_url_redaction_handles_structural_sensitive_field_suffixes(field: str) -> None:
    rendered = redact_url(f"https://example.test/?{field}=suffix-marker")

    assert "suffix-marker" not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.parametrize(
    "field",
    [
        "apiToken",
        "accessToken",
        "privateKey",
        "credential",
        "github_token_value",
        "some_password_hint",
        "proxyAuthorization",
        "sessionCookie",
    ],
)
def test_structured_redaction_rejects_compound_secret_field_names(field: str) -> None:
    assert redact_value({field: "synthetic-secret"}) == {field: "[REDACTED]"}


def test_structured_redaction_only_preserves_numeric_usage_token_fields() -> None:
    assert redact_value({"reasoning_tokens": 7, "token_count": 3}) == {
        "reasoning_tokens": 7,
        "token_count": 3,
    }
    assert redact_value({"reasoning_tokens": "synthetic-secret"}) == {
        "reasoning_tokens": "[REDACTED]"
    }
    assert redact_value({"credential_configured": True}) == {
        "credential_configured": True
    }
    context_counts = {
        "system_tokens": 300,
        "history_tokens": 1200,
        "repo_map_tokens": 80,
        "memory_tokens": 40,
        "tool_schema_tokens": 700,
        "message_estimate_tokens": 7900,
        "image_estimate_tokens": 1024,
        "serialized_message_tokens": 6_876,
        "native_tool_schema_tokens": 100,
        "opaque_transport_estimate_tokens": 6_000,
        "required_input_tokens": 58_773,
        "requested_completion_limit": 1200,
    }
    assert redact_value(context_counts) == context_counts
    for field in context_counts:
        assert redact_value({field: "PRIVATE-ACCESS-TOKEN"}) == {
            field: "[REDACTED]"
        }
    assert redact_value(
        {
            "assistant_text_chars": "synthetic context content",
            "opaque_transport_estimate_enabled": "true",
            "api_key_tokens": 7,
        }
    ) == {
        "assistant_text_chars": "[REDACTED]",
        "opaque_transport_estimate_enabled": "[REDACTED]",
        "api_key_tokens": "[REDACTED]",
    }
    assert redact_value(
        {"input_limit": None, "opaque_transport_estimate_enabled": None}
    ) == {"input_limit": None, "opaque_transport_estimate_enabled": None}


def test_redaction_handles_nested_escaped_and_multiline_assignments() -> None:
    escaped = r'payload={\"password\": \"synthetic escaped marker\"}'
    multiline = 'payload={"password": "line one\nline two synthetic marker"}'

    assert "synthetic escaped marker" not in redact_text(escaped)
    assert "line two synthetic marker" not in redact_text(multiline)


def test_redaction_handles_escaped_quotes_without_consuming_following_fields() -> None:
    value = (
        r'payload={\"password\": \"secret with \\\"quote\\\" '
        r'synthetic escaped marker\", \"other\": \"safe\"}'
    )

    rendered = redact_text(value)

    assert "synthetic escaped marker" not in rendered
    assert r'\"password\": \"[REDACTED]\"' in rendered
    assert r'\"other\": \"safe\"' in rendered


@pytest.mark.parametrize(
    "value",
    [
        r'prefix payload={\"password\": \"synthetic escaped marker\"} suffix\n',
        (
            r'prefix payload={\"password\": \"secret with \\\"quote\\\" '
            r'synthetic escaped marker\", \"other\": \"safe\"} suffix\n'
        ),
        'prefix payload={"password": "line one\nline two synthetic marker"} suffix\n',
    ],
)
def test_streaming_redactor_never_emits_nested_or_multiline_secret(
    value: str,
) -> None:
    marker = "synthetic escaped marker" if "escaped" in value else "synthetic marker"

    for split in range(len(value) + 1):
        redactor = StreamingRedactor()
        emitted = (
            redactor.feed(value[:split])
            + redactor.feed(value[split:])
            + redactor.finish()
        )

        assert marker not in emitted


def test_streaming_redactor_withholds_unbounded_tokens() -> None:
    redactor = StreamingRedactor(max_token_characters=256)

    emitted = redactor.feed("x" * 257)
    assert emitted == "[long unbroken output token withheld]"
    assert redactor.feed("still-hidden ") == ""
    assert redactor.feed("safe\n") == "safe\n"


def test_streaming_redactor_withholds_long_token_before_secret_scan(monkeypatch) -> None:
    def fail_if_scanned(_value: str) -> int | None:
        raise AssertionError("long unbroken token should be withheld before secret scanning")

    monkeypatch.setattr(
        redaction_module,
        "_incomplete_secret_assignment_start",
        fail_if_scanned,
    )
    redactor = StreamingRedactor(max_token_characters=256)

    emitted = redactor.feed("x" * 257)

    assert emitted == LONG_TOKEN_WITHHELD_MARKER


@pytest.mark.parametrize(
    ("opening", "interior", "ending"),
    [
        ('password="', ' continued \\" quoted ', '" safe\n'),
        ("password='", " continued \\' quoted ", "' safe\n"),
        (r'password=\"', r' continued \\\" quoted ', r'\"' + " safe\n"),
        ("Authorization: Bearer ", " continued whitespace ", "\r\nsafe\n"),
        ("Cookie: ", " continued whitespace ", "\nsafe\n"),
    ],
)
@pytest.mark.parametrize("finish_early", [False, True])
def test_streaming_redactor_withholds_oversized_structured_values(
    opening: str, interior: str, ending: str, finish_early: bool
) -> None:
    redactor = StreamingRedactor()
    chunks = [opening + "synthetic " * 900, interior, " tail marker"]
    emitted = redactor.feed(chunks[0])
    assert emitted == LONG_TOKEN_WITHHELD_MARKER
    for chunk in chunks[1:]:
        assert redactor.feed(chunk) == ""
        assert len(redactor._buffer) <= redactor.max_token_characters
    if finish_early:
        assert redactor.finish() == ""
        return
    emitted += redactor.feed(ending[:1])
    emitted += redactor.feed(ending[1:])
    emitted += redactor.finish()
    assert emitted.endswith("safe\n")
    assert "continued" not in emitted
    assert "tail marker" not in emitted
    assert "synthetic" not in emitted



@pytest.mark.parametrize("prefix", ["", "ordinary prefix "])
@pytest.mark.parametrize("field", ["password", "OPENAI_API_KEY"])
def test_streaming_redactor_oversized_quote_without_value_whitespace(
    prefix: str, field: str
) -> None:
    redactor = StreamingRedactor()
    emitted = redactor.feed(prefix + field + '="' + "x" * 8200 + "\\")
    assert emitted.endswith(LONG_TOKEN_WITHHELD_MARKER)
    assert redactor.feed('" still hidden ') == ""
    assert redactor.feed("synthetic tail") == ""
    assert redactor.feed('" safe\n') == " safe\n"
    assert redactor.finish() == ""


@pytest.mark.parametrize(
    ("opening", "ending"),
    [('password="', '" safe\n'), ("Cookie: ", "\nsafe\n")],
)
def test_streaming_redactor_oversized_value_owns_nested_marker(
    opening: str, ending: str
) -> None:
    redactor = StreamingRedactor()
    chunk = (
        opening + "synthetic " * 900
        + "-----BEGIN PRIVATE KEY-----"
        + " synthetic nested marker "
        + "-----END PRIVATE KEY----- trailing marker"
    )
    assert redactor.feed(chunk) == LONG_TOKEN_WITHHELD_MARKER
    assert redactor.feed(" continuation marker ") == ""
    assert redactor.feed(ending).endswith("safe\n")
    assert redactor.finish() == ""



def test_secret_candidate_scanner_reports_kinds_without_values() -> None:
    private_key = "-----BEGIN PRIVATE KEY-----"
    provider_key = "sk-proj-abcdefghijklmnopqrstuvwxyz"
    findings = find_secret_candidates(
        f"{private_key}\nOPENAI_API_KEY={provider_key}\npassword=hunter2-secret"
    )

    assert [(finding.kind, finding.line_number) for finding in findings] == [
        ("private key", 1),
        ("provider API key", 2),
        ("secret assignment", 2),
        ("secret assignment", 3),
    ]
    assert provider_key not in repr(findings)


def test_secret_candidate_scanner_ignores_placeholders() -> None:
    assert (
        find_secret_candidates(
            'api_key="your_api_key_here"\n'
            'password="EXAMPLE_PASSWORD"\n'
            'auth_token="${AUTH_TOKEN}"'
        )
        == ()
    )
