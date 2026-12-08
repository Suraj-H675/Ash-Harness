"""Cheap persistent status data for Ash's retained terminal surface."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ash.ui.safe_text import terminal_safe_text

if TYPE_CHECKING:
    from ash.config import AshConfig
    from ash.core.loop import AshLoop


@dataclass(frozen=True)
class StatusFields:
    """Terminal-safe runtime state, before the renderer chooses a layout."""

    model: str
    effort: str
    mode: str  # empty for the ordinary interactive policy
    limited_isolation: bool
    directory: str

    def through_safety(self) -> str:
        parts = [self.model, self.effort]
        if self.mode:
            parts.append(self.mode)
        if self.limited_isolation:
            parts.append("⚠ limited isolation")
        return "  ·  ".join(parts)

    def full_text(self) -> str:
        return f"{self.through_safety()}  ·  {self.directory}"


class StatusLine:
    """Expose status values without filesystem, Git, or database probes."""

    def __init__(
        self,
        loop: AshLoop,
        config: AshConfig,
        sandbox: Any | None = None,
    ) -> None:
        self.loop = loop
        self.config = config
        self.sandbox = sandbox
        self._directory = _display_directory(loop.project_root)

    def left(self) -> str:
        """Return the unabridged text for callers that do not compose a status row."""
        return self.snapshot().full_text()

    def snapshot(self) -> StatusFields:
        """Read display fields without changing permissions or probing the filesystem."""

        active_model = str(
            getattr(self.loop, "active_model_id", self.config.model)
            or self.config.model
        )
        model_name = active_model.rsplit("/", 1)[-1] or active_model
        effort = getattr(self.loop, "reasoning_effort_label", None)
        if not isinstance(effort, str):
            capabilities = getattr(
                getattr(self.loop, "provider", None), "capabilities", None
            )
            support = getattr(capabilities, "reasoning_effort", None)
            selected = getattr(self.loop, "reasoning_effort", None)
            effective = selected or getattr(support, "default", None)
            effort = (
                f"effort {effective or 'default'}"
                if support is not None
                else "effort unavailable"
            )
        mode = getattr(getattr(self.loop, "permission_policy", None), "mode", None)
        mode_value = getattr(mode, "value", str(mode or ""))
        return StatusFields(
            model=terminal_safe_text(model_name, single_line=True),
            effort=terminal_safe_text(effort, single_line=True),
            mode=(
                terminal_safe_text(mode_value, single_line=True)
                if mode_value and mode_value != "interactive" else ""
            ),
            limited_isolation=(
                self.sandbox is not None and not self.sandbox.is_fully_isolated()
            ),
            directory=terminal_safe_text(self._directory, single_line=True),
        )

    def context_usage(self) -> tuple[int, int]:
        """Return current prompt-context use and the usable context ceiling."""

        fallback_maximum = max(
            1,
            self.config.max_context_tokens - self.config.max_completion_tokens,
        )
        maximum = max(
            1,
            int(getattr(self.loop, "_last_context_maximum", fallback_maximum)),
        )
        used = max(0, int(getattr(self.loop, "_last_context_tokens", 0)))
        return used, maximum


def _display_directory(root: Path) -> str:
    resolved = root.expanduser().resolve()
    home = Path.home().resolve()
    try:
        relative = resolved.relative_to(home)
    except ValueError:
        return str(resolved)
    if not relative.parts:
        return "~"
    return "~/" + relative.as_posix()
