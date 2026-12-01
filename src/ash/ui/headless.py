"""Non-interactive event UI for scripts and CI."""

from __future__ import annotations

import json
import sys
from contextlib import nullcontext
from typing import Any, Callable, TextIO

from rich.console import Console

from ash.core.events import envelope_event
from ash.ui.safe_text import terminal_safe_text


class HeadlessUI:
    """Consume loop UI events without terminal control sequences."""

    def __init__(
        self,
        *,
        output_format: str = "text",
        stream: TextIO | None = None,
    ) -> None:
        if output_format not in {"text", "json", "stream-json"}:
            raise ValueError(f"Unsupported output format: {output_format}")
        self.output_format = output_format
        self.stream = stream or sys.stdout
        self.console = Console(file=sys.stderr, force_terminal=False, no_color=True)
        self._listeners: set[Callable[[dict[str, Any]], None]] = set()
        self._event_enricher: Callable[[dict[str, Any]], dict[str, Any]] = (
            envelope_event
        )
        self._runtime_events_bound = False
        self._last_runtime_completion: dict[str, Any] | None = None
        self._defer_runtime_completion = False

    @property
    def has_approval_callback(self) -> bool:
        return False

    @property
    def supports_mcp_interactions(self) -> bool:
        return False

    def review_mcp_sampling(
        self, server: str, stage: str, payload: dict[str, Any]
    ) -> bool:
        del server, stage, payload
        return False

    def request_mcp_elicitation(
        self, server: str, message: str, schema: dict[str, Any]
    ) -> dict[str, Any]:
        del server, message, schema
        return {"action": "decline"}

    def begin_turn(self):
        return nullcontext()

    def finalize_turn(self) -> None:
        return None

    def print_token(self, text: str) -> None:
        if not text or self._runtime_events_bound:
            return
        event = self._prepare({"type": "assistant.delta", "text": text})
        self._notify(event)
        if self.output_format == "stream-json":
            self._emit(event)

    def print_thought(self, text: str) -> None:
        if not text or self._runtime_events_bound:
            return
        event = self._prepare({"type": "reasoning.delta", "text": text})
        self._notify(event)
        if self.output_format == "stream-json":
            self._emit(event)

    def update_token_count(self, current: int, maximum: int | None = None) -> None:
        if self._runtime_events_bound:
            return
        event = self._prepare(
            {"type": "context.usage", "current": current, "maximum": maximum}
        )
        self._notify(event)
        if self.output_format == "stream-json":
            self._emit(event)

    def request_tool_approval(self, tool_name: str, arguments: dict[str, Any]) -> bool:
        return False

    def show_plan(self, execution: Any) -> bool:
        if self.output_format == "stream-json":
            self._emit(
                self._prepare(
                    {
                        "type": "plan.denied",
                        "plan_id": execution.contract.contract_id,
                        "reason": "headless mode cannot approve a generated plan",
                    }
                )
            )
        return False

    def emit_result(self, payload: dict[str, Any]) -> None:
        if self._runtime_events_bound:
            if self.output_format == "stream-json":
                if (
                    self._defer_runtime_completion
                    and self._last_runtime_completion is not None
                ):
                    # The one-shot result enriches the terminal event, not the
                    # durable journal. Preserve its actual runtime identity.
                    terminal = self._last_runtime_completion
                    event = {**terminal, **payload, "type": terminal["type"]}
                    if "model" in terminal:
                        event["model"] = terminal["model"]
                    self._notify(event)
                    self._emit(event)
                    return
                if not self._defer_runtime_completion:
                    # The runtime already streamed the authoritative completion.
                    return
            if self.output_format == "json" and self._last_runtime_completion is not None:
                # Reuse the authoritative runtime envelope. Calling the runtime
                # enricher here would queue a second durable turn.completed event.
                terminal = self._last_runtime_completion
                event = {**terminal, **payload, "type": "turn.completed"}
                if terminal["type"] != "turn.completed":
                    # Keep the existing one-shot JSON result discriminator,
                    # while identifying the actual durable event it projects.
                    event["runtime_terminal_type"] = terminal["type"]
                self._emit(event)
                return
        if self.output_format in {"json", "stream-json"}:
            event = self._prepare({"type": "turn.completed", **payload})
            self._emit(event)
        else:
            print(
                terminal_safe_text(str(payload["response"])),
                file=self.stream,
                flush=True,
            )

    def emit_error(self, payload: dict[str, Any]) -> None:
        event = self._prepare({"type": "error", "error": payload})
        self._notify(event)
        if self.output_format in {"json", "stream-json"}:
            self._emit(event)
        else:
            message = terminal_safe_text(
                str(payload.get("message") or "Unknown error"), single_line=True
            )
            category = terminal_safe_text(
                str(payload.get("category") or "internal"), single_line=True
            )
            remedy = payload.get("remedy")
            print(f"Error [{category}]: {message}", file=sys.stderr)
            if remedy:
                print(
                    "Remedy: "
                    + terminal_safe_text(str(remedy), single_line=True),
                    file=sys.stderr,
                )

    def emit_event(self, payload: dict[str, Any]) -> None:
        event = self._prepare(payload)
        if self._runtime_events_bound and (
            event.get("type") == "turn.completed"
            or (
                self._defer_runtime_completion
                and event.get("type") == "turn.finalized.tool_free"
            )
        ):
            self._last_runtime_completion = dict(event)
            if self.output_format == "stream-json" and self._defer_runtime_completion:
                return
        self._notify(event)
        if self.output_format == "stream-json":
            self._emit(event)

    def set_defer_runtime_completion(self, enabled: bool) -> None:
        """Delay stream-JSON completion until one-shot post-processing succeeds."""

        self._defer_runtime_completion = bool(enabled)

    def set_event_enricher(
        self, enricher: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> None:
        """Bind runtime context enrichment for UI-originated stream events."""

        self._event_enricher = enricher
        self._runtime_events_bound = True

    def _prepare(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._event_enricher(dict(payload))

    def _emit(self, payload: dict[str, Any]) -> None:
        print(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            file=self.stream,
            flush=True,
        )

    def subscribe(
        self, listener: Callable[[dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Subscribe to runtime events and return an idempotent unsubscribe callback."""

        self._listeners.add(listener)

        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    def _notify(self, payload: dict[str, Any]) -> None:
        for listener in tuple(self._listeners):
            listener(dict(payload))
