"""Central tool permission policy for Ash runtime modes."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ash.safety.grants import MatchOperator, PermissionRule, RuleEffect
from ash.safety.guard import SafetyGuard


MAX_SESSION_PERMISSION_RULES = 1024


class PolicyAction(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class PermissionMode(str, Enum):
    INTERACTIVE = "interactive"
    AUTO_EDIT = "auto_edit"
    PLAN = "plan"
    AUTO_APPROVE = "auto_approve"
    DRY_RUN = "dry_run"


READ_ONLY_TOOLS = frozenset(
    {
        "read_file",
        "read_files",
        "list_dir",
        "glob_files",
        "search_text",
        "find_symbol",
        "find_references",
        "lsp",
        "git_status",
        "git_diff",
        "workspace_diff",
        "git_log",
        "list_skills",
        "activate_skill",
        "search_tools",
        "search_sessions",
        "list_remote_agents",
        "list_remote_agent_tasks",
        "recover_remote_agent_task",
        "remote_agent_task_status",
        "list_automations",
        # Goal progress mutates only Ash-owned session bookkeeping. Treat it
        # like other safe model-state tools so it never prompts for approval;
        # DRY_RUN still denies it before this read-only/safe-state branch.
        "update_goal",
        "browser_snapshot",
        "browser_tabs",
        "browser_wait",
        "ask_user",
        "test_slow_read",
        "test_cancellable_read",
    }
)
EDIT_TOOLS = frozenset(
    {
        "write_file",
        "replace_file_content",
        "replace_file_edits",
        "whole_edit",
        "apply_patch",
    }
)


def is_read_only_tool_call(tool_name: str, arguments: dict[str, Any] | None) -> bool:
    return tool_name in READ_ONLY_TOOLS or (
        tool_name == "background_process"
        and isinstance(arguments, dict)
        and arguments.get("action") in {"list", "poll", "wait"}
    )


@dataclass(frozen=True)
class PolicyDecision:
    action: PolicyAction
    reason: str
    rule_id: str | None = None


class PermissionPolicy:
    """Resolve a tool call to allow, ask, or deny for the active mode."""

    def __init__(
        self,
        mode: str | PermissionMode = PermissionMode.INTERACTIVE,
        *,
        managed_rules: list[PermissionRule] | None = None,
        persistent_tool_grants: set[str] | None = None,
        persistent_rules: list[PermissionRule] | None = None,
        session_rules: list[PermissionRule] | None = None,
    ):
        self.mode = PermissionMode(mode)
        self.managed_rules = list(managed_rules or ())
        self.persistent_rules = list(persistent_rules or ())
        self.session_rules = list(session_rules or ())
        if len(self.session_rules) > MAX_SESSION_PERMISSION_RULES:
            raise ValueError(
                "session permission rules exceed the runtime limit "
                f"({MAX_SESSION_PERMISSION_RULES})"
            )
        if persistent_tool_grants:
            existing = {rule.rule_id for rule in self.persistent_rules}
            for tool_name in persistent_tool_grants:
                rule = PermissionRule.create(RuleEffect.ALLOW, tool_name)
                if rule.rule_id not in existing:
                    self.persistent_rules.append(rule)
                    existing.add(rule.rule_id)

    @property
    def persistent_tool_grants(self) -> set[str]:
        """Compatibility view of unscoped persistent allow rules."""

        return {
            rule.tool_name
            for rule in self.persistent_rules
            if rule.effect == RuleEffect.ALLOW and not rule.scoped
        }

    @persistent_tool_grants.setter
    def persistent_tool_grants(self, tool_names: set[str]) -> None:
        retained = [
            rule
            for rule in self.persistent_rules
            if rule.scoped or rule.effect != RuleEffect.ALLOW
        ]
        retained.extend(
            PermissionRule.create(RuleEffect.ALLOW, tool_name)
            for tool_name in sorted(tool_names)
        )
        self.persistent_rules = retained

    def set_persistent_rules(self, rules: list[PermissionRule]) -> None:
        self.persistent_rules = list(rules)

    def set_managed_rules(self, rules: list[PermissionRule]) -> None:
        self.managed_rules = list(rules)

    def add_session_rule(self, rule: PermissionRule) -> bool:
        if any(existing.rule_id == rule.rule_id for existing in self.session_rules):
            return False
        if len(self.session_rules) >= MAX_SESSION_PERMISSION_RULES:
            raise OverflowError(
                "session permission rule limit reached "
                f"({MAX_SESSION_PERMISSION_RULES})"
            )
        self.session_rules.append(rule)
        return True

    def unconditionally_denied_tools(self) -> set[str]:
        """Return names with a deny that applies to every argument combination."""
        return {
            rule.tool_name
            for rules in (self.managed_rules, self.session_rules, self.persistent_rules)
            for rule in rules
            if rule.effect == RuleEffect.DENY and not rule.scoped
        }

    @property
    def restricts_file_reads(self) -> bool:
        return any(
            rule.tool_name == "read_file"
            and bool(rule.matchers)
            and rule.matchers[0].operator == MatchOperator.OUTSIDE_FILES
            for rules in (self.managed_rules, self.session_rules, self.persistent_rules)
            for rule in rules
        )

    def _matching_rule(
        self,
        effect: RuleEffect,
        tool_name: str,
        arguments: dict[str, Any],
        read_guard: SafetyGuard | None = None,
    ) -> PermissionRule | None:
        return next(
            (
                rule
                for rule in (
                    *self.managed_rules,
                    *self.session_rules,
                    *self.persistent_rules,
                )
                if rule.effect == effect and rule.matches(tool_name, arguments, read_guard=read_guard)
            ),
            None,
        )

    def evaluate(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        read_guard: SafetyGuard | None = None,
    ) -> PolicyDecision:
        read_only = is_read_only_tool_call(tool_name, arguments)
        if self.mode == PermissionMode.DRY_RUN:
            return PolicyDecision(
                PolicyAction.DENY, "dry-run mode forbids side effects"
            )
        deny_rule = self._matching_rule(RuleEffect.DENY, tool_name, arguments, read_guard)
        if deny_rule is not None:
            return PolicyDecision(
                PolicyAction.DENY,
                "matched deny rule",
                deny_rule.rule_id,
            )
        if tool_name == "read_files":
            # A grouped read must not bypass the existing user/managed
            # read_file rules, including path-scoped denials and asks.
            # Validate the actual individual file requests separately;
            # malformed batches are rejected by the tool schema downstream.
            file_requests = arguments.get("files")
            pending_ask: PolicyDecision | None = None
            if self.restricts_file_reads and (
                not isinstance(file_requests, list)
                or not file_requests
                or any(not isinstance(item, dict) for item in file_requests)
            ):
                return PolicyDecision(PolicyAction.DENY, "unverified scoped read batch")
            if isinstance(file_requests, list):
                for item in file_requests:
                    if not isinstance(item, dict):
                        continue
                    decision = self.evaluate("read_file", item, read_guard=read_guard)
                    if decision.action == PolicyAction.DENY:
                        return decision
                    if decision.action == PolicyAction.ASK:
                        pending_ask = decision
                if pending_ask is not None:
                    return pending_ask
        if self.mode == PermissionMode.PLAN and not read_only:
            return PolicyDecision(PolicyAction.DENY, "plan mode is read-only")
        ask_rule = self._matching_rule(RuleEffect.ASK, tool_name, arguments)
        if ask_rule is not None:
            return PolicyDecision(
                PolicyAction.ASK,
                "matched ask rule",
                ask_rule.rule_id,
            )
        if read_only:
            return PolicyDecision(PolicyAction.ALLOW, "read-only tool")
        allow_rule = self._matching_rule(RuleEffect.ALLOW, tool_name, arguments)
        if allow_rule is not None:
            return PolicyDecision(
                PolicyAction.ALLOW,
                "matched allow rule",
                allow_rule.rule_id,
            )
        if self.mode == PermissionMode.AUTO_APPROVE:
            return PolicyDecision(PolicyAction.ALLOW, "full auto mode")
        if self.mode == PermissionMode.AUTO_EDIT and tool_name in EDIT_TOOLS:
            return PolicyDecision(PolicyAction.ALLOW, "auto-edit mode")
        return PolicyDecision(PolicyAction.ASK, "interactive approval required")
