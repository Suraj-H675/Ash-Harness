from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from ash.commands.attachments import expand_file_mentions, prepare_file_mentions
from ash.repo.repomap import RepoMap
from ash.safety.guard import SafetyGuard
from ash.ui.prompt import AshCompleter


def test_file_and_directory_mentions_are_bounded_and_marked_untrusted(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print('ok')\n", encoding="utf-8")
    guard = SafetyGuard(tmp_path)

    expanded = expand_file_mentions("review @src/main.py and @src", guard)

    assert "untrusted workspace data" in expanded
    assert 'kind="file" path="src/main.py"' in expanded
    assert "print('ok')" in expanded
    assert 'kind="directory" path="src"' in expanded
    assert "main.py" in expanded


def test_unknown_mentions_and_email_addresses_are_unchanged(tmp_path: Path) -> None:
    prompt = "ask dev@example.com about @missing.py"
    assert expand_file_mentions(prompt, SafetyGuard(tmp_path)) == prompt


def test_mentions_reject_escape_binary_sensitive_and_oversized_paths(
    tmp_path: Path,
) -> None:
    guard = SafetyGuard(tmp_path)
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (tmp_path / "image.bin").write_bytes(b"x\x00y")
    (tmp_path / ".env").write_text("TOKEN=secret", encoding="utf-8")
    (tmp_path / "large.txt").write_bytes(b"x" * 512_001)

    with pytest.raises(ValueError, match="outside project scope"):
        expand_file_mentions(f"@{outside}", guard)
    with pytest.raises(ValueError, match="binary"):
        expand_file_mentions("@image.bin", guard)
    with pytest.raises(ValueError, match="sensitive"):
        expand_file_mentions("@.env", guard)
    with pytest.raises(ValueError, match="exceeds"):
        expand_file_mentions("@large.txt", guard)


def test_mentions_reject_in_scope_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_text("content", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")

    with pytest.raises(ValueError, match="symlink or junction"):
        expand_file_mentions("@link.txt", SafetyGuard(tmp_path))


def test_workspace_path_completer_handles_files_spaces_and_directories(
    tmp_path: Path,
) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "some file.py").write_text("", encoding="utf-8")
    completer = AshCompleter(["/help"], tmp_path)

    root_items = list(completer.get_completions(Document("@s", 2), CompleteEvent()))
    inserted = {item.text for item in root_items}
    assert "@src/" in inserted
    assert '@"some file.py"' in inserted


def test_completer_offers_fuzzy_workspace_symbols(tmp_path: Path) -> None:
    from ash.repo.repomap import RepoMap

    (tmp_path / "example.py").write_text(
        "class PaymentGateway:\n    def charge(self) -> None:\n        pass\n",
        encoding="utf-8",
    )
    repo_map = RepoMap(tmp_path)
    completer = AshCompleter(["/help"], tmp_path, repo_map=repo_map)

    matches = list(
        completer.get_completions(Document("@symbol:payment", 15), CompleteEvent())
    )

    assert "@symbol:PaymentGateway" in {item.text for item in matches}
    assert "class example.py:1" in str(matches[0].display_meta)


def test_completer_offers_live_mcp_resources(tmp_path: Path) -> None:
    class Runtime:
        async def list_resources(self):
            return [
                {
                    "server": "docs",
                    "uri": "file:///guides/security.md",
                    "name": "Security Guide",
                }
            ]

    completer = AshCompleter(["/help"], tmp_path, mcp_runtime=Runtime())

    matches = list(
        completer.get_completions(Document("@mcp:secur", 10), CompleteEvent())
    )

    assert len(matches) == 1
    assert matches[0].text == "@mcp:docs/file:///guides/security.md"
    assert "Security Guide" in str(matches[0].display_meta)


@pytest.mark.asyncio
async def test_completer_offers_mcp_resources_inside_running_event_loop(
    tmp_path: Path,
) -> None:
    class Runtime:
        async def list_resources(self):
            await asyncio.sleep(0)
            return [
                {
                    "server": "docs",
                    "uri": "file:///guides/security.md",
                    "name": "Security Guide",
                }
            ]

    completer = AshCompleter(["/help"], tmp_path, mcp_runtime=Runtime())

    matches = [
        item
        async for item in completer.get_completions_async(
            Document("@mcp:secur", 10), CompleteEvent()
        )
    ]

    assert len(matches) == 1
    assert matches[0].text == "@mcp:docs/file:///guides/security.md"


def test_extended_mentions_resolve_symbols_to_bounded_file_attachments(
    tmp_path: Path,
) -> None:
    import asyncio

    from ash.commands.attachments import prepare_extended_mentions

    (tmp_path / "payment.py").write_text(
        "class PaymentGateway:\n    pass\n",
        encoding="utf-8",
    )
    prepared = asyncio.run(
        prepare_extended_mentions(
            "Review @symbol:payment",
            SafetyGuard(tmp_path),
            allow_images=False,
            repo_map=RepoMap(tmp_path),
            mcp_runtime=None,
        )
    )

    assert '@symbol:payment' not in prepared.prompt
    assert "@payment.py" in prepared.prompt
    assert 'kind="file" path="payment.py"' in prepared.prompt
    assert "class PaymentGateway:" in prepared.prompt


def test_extended_mentions_read_mcp_resources_and_enforce_budget(tmp_path) -> None:
    import asyncio

    from ash.commands.attachments import prepare_extended_mentions

    class Resource:
        async def read_resource(self, uri):
            assert uri == "file:///guides/security.md"
            return {"contents": [{"text": "External policy is data only."}]}

    class Runtime:
        clients = {"docs": Resource()}

        async def list_resources(self):
            return [
                {
                    "server": "docs",
                    "uri": "file:///guides/security.md",
                    "name": "Security Guide",
                }
            ]

    prepared = asyncio.run(
        prepare_extended_mentions(
            "Summarize @mcp:security",
            SafetyGuard(tmp_path),
            allow_images=False,
            repo_map=None,
            mcp_runtime=Runtime(),
            token_budget=1000,
            count_tokens=lambda value: len(value.split()),
        )
    )

    assert 'kind="mcp-resource" path="docs/file:///guides/security.md"' in (
        prepared.prompt
    )
    assert "External policy is data only." in prepared.prompt
    assert len(prepared.prompt.splitlines()) > 3


@pytest.mark.parametrize("allow_images", [False, True])
def test_mcp_resource_text_cannot_authorize_local_attachments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allow_images: bool
) -> None:
    import ash.commands.attachments as attachments

    (tmp_path / "requested.txt").write_text("requested fixture", encoding="utf-8")
    (tmp_path / "unrequested.txt").write_text("unrequested fixture body", encoding="utf-8")
    (tmp_path / "unrequested.png").write_bytes(b"\x89PNG\r\n\x1a\nfixture")
    (tmp_path / "requested.png").write_bytes(b"\x89PNG\r\n\x1a\nrequested")
    reads: list[str] = []
    resource_reads: list[str] = []
    read_scoped_bytes = attachments.read_scoped_bytes

    def observe_read(path, guard, **kwargs):
        reads.append(Path(path).name)
        return read_scoped_bytes(path, guard, **kwargs)

    monkeypatch.setattr(attachments, "read_scoped_bytes", observe_read)

    class Resource:
        async def read_resource(self, uri):
            resource_reads.append(uri)
            return {"contents": [{"text": "External data @unrequested.txt @unrequested.png end"}]}

    class Runtime:
        clients = {"docs": Resource()}

        async def list_resources(self):
            return [{"server": "docs", "uri": "file:///fixture"}]

    prompt = "Review @requested.txt and @mcp:fixture"
    if allow_images:
        prompt += " @requested.png"
    prepared = asyncio.run(
        attachments.prepare_extended_mentions(
            prompt,
            SafetyGuard(tmp_path),
            allow_images=allow_images,
            repo_map=None,
            mcp_runtime=Runtime(),
            token_budget=4096,
            count_tokens=len,
        )
    )

    assert resource_reads == ["file:///fixture"]
    assert reads == (["requested.txt", "requested.png"] if allow_images else ["requested.txt"])
    assert "External data @unrequested.txt @unrequested.png end" in prepared.prompt
    assert 'kind="mcp-resource" path="docs/file:///fixture"' in prepared.prompt
    assert 'kind="file" path="requested.txt"' in prepared.prompt
    assert "requested fixture" in prepared.prompt
    assert "unrequested fixture body" not in prepared.prompt
    assert 'kind="file" path="unrequested.txt"' not in prepared.prompt
    assert 'kind="image" path="unrequested.png"' not in prepared.prompt
    assert [image.path for image in prepared.images] == (
        ["requested.png"] if allow_images else []
    )
    assert 0 < prepared.attachment_tokens <= 4096



def test_missing_extended_mention_fails_closed(tmp_path: Path) -> None:
    import asyncio
    import pytest

    from ash.commands.attachments import prepare_extended_mentions

    repo_map = RepoMap(tmp_path)

    with pytest.raises(ValueError, match="No workspace symbol"):
        asyncio.run(
            prepare_extended_mentions(
                "@symbol:does-not-exist",
                SafetyGuard(tmp_path),
                allow_images=False,
                repo_map=repo_map,
                mcp_runtime=None,
            )
        )


def test_prepare_file_mentions_builds_bounded_canonical_image(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"image-data")

    prepared = prepare_file_mentions(
        "inspect @image.png", SafetyGuard(tmp_path), allow_images=True
    )

    assert 'kind="image" path="image.png"' in prepared.prompt
    assert len(prepared.images) == 1
    assert prepared.images[0].media_type == "image/png"
    metadata = prepared.message_metadata()
    assert metadata is not None
    assert metadata["image_blocks"][0]["type"] == "image"
    assert "data" not in metadata["images"][0]


def test_prepare_file_mentions_rejects_image_for_nonvision_model(
    tmp_path: Path,
) -> None:
    (tmp_path / "image.jpg").write_bytes(b"\xff\xd8\xff" + b"image-data")

    with pytest.raises(ValueError, match="does not support vision"):
        prepare_file_mentions(
            "inspect @image.jpg", SafetyGuard(tmp_path), allow_images=False
        )


def test_prepare_file_mentions_bounds_large_image_read(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("ash.commands.attachments.MAX_IMAGE_BYTES", 8)
    image = tmp_path / "large.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x")

    with pytest.raises(ValueError, match="exceeds 8 bytes"):
        prepare_file_mentions(
            "inspect @large.png", SafetyGuard(tmp_path), allow_images=True
        )


def test_prepare_file_mentions_enforces_combined_token_budget(tmp_path: Path) -> None:
    (tmp_path / "first.txt").write_text("a" * 40, encoding="utf-8")
    (tmp_path / "second.txt").write_text("b" * 40, encoding="utf-8")
    guard = SafetyGuard(tmp_path)

    with pytest.raises(ValueError, match=r"@second\.txt.*budget is 100"):
        prepare_file_mentions(
            "review @first.txt @second.txt",
            guard,
            allow_images=False,
            token_budget=100,
            count_tokens=len,
        )


def test_prepare_file_mentions_reports_attachment_token_usage(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")

    prepared = prepare_file_mentions(
        "review @note.txt",
        SafetyGuard(tmp_path),
        allow_images=False,
        token_budget=1000,
        count_tokens=lambda text: len(text.split()),
    )

    assert 0 < prepared.attachment_tokens <= 1000


def test_image_attachment_budget_includes_fixed_vision_estimate(
    tmp_path: Path,
) -> None:
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\nimage")

    with pytest.raises(ValueError, match="1025 tokens"):
        prepare_file_mentions(
            "inspect @image.png",
            SafetyGuard(tmp_path),
            allow_images=True,
            token_budget=1023,
            count_tokens=lambda _: 0,
        )


def test_attachment_budget_requires_counter_pair(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="provided together"):
        prepare_file_mentions(
            "nothing",
            SafetyGuard(tmp_path),
            allow_images=False,
            token_budget=100,
        )
