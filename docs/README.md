# Ash Documentation

This index separates maintained contracts and architecture from historical
planning material. The source tree and installed package both use the
canonical `ash.*` namespace under `src/ash`.

Native Windows 11 is the product development target; historical platform results
remain regression evidence, not a native runtime acceptance claim. See the
[platform support section](../README.md#platform-support) for current boundaries.

## Local engineering notes

Use the repository-root .private/ directory for local-only development notes and
curated evidence. Git ignores it and source distributions exclude it. Do not
store credentials or signing keys there, force-add its contents, or place them
in a distributable artifact. Keep maintained public contracts in docs/.

## Architecture

- [Context and memory specification](architecture/CONTEXT_AND_MEMORY_SPECIFICATION.md)
- [Harness research and target architecture](architecture/HARNESS_RESEARCH_2026.md)
- [Production harness parity](architecture/PRODUCTION_HARNESS_PARITY.md)
- [System prompts and templates](architecture/SYSTEM_PROMPTS_AND_TEMPLATES.md)

## Audits and Benchmarks

- [Parity audit and continuation evidence](audits/PARITY_AUDIT_2026.md)
- [Setup and onboarding benchmark](audits/SETUP_HARNESS_BENCHMARK_2026.md)

## Guides

- [Context management](guides/CONTEXT_MANAGEMENT.md)
- [Durable automation](guides/DURABLE_AUTOMATION.md)
- [Durable session branching](guides/SESSION_BRANCHING.md)
- [Extension authoring](guides/EXTENSIONS.md)
- [Permissions and managed policy](guides/PERMISSIONS.md)
- [Remote access](guides/REMOTE_ACCESS.md)
- [Maintenance and recovery](guides/MAINTENANCE.md)
- [Releasing Ash](guides/RELEASING.md)

## Reference

- [Agent task contract v1](reference/AGENT_TASKS_V1.md)
- [Runtime event schema v1](reference/EVENT_SCHEMA_V1.md)
- [Hook contract v1](reference/HOOKS_V1.md)
- [Plugin API v1](reference/PLUGIN_API_V1.md)
- [Canonical provider messages](reference/PROVIDER_MESSAGES.md)
- [Provider and capability registry](reference/PROVIDER_REGISTRY.md)
- [Tool specifications](reference/TOOL_SPECIFICATIONS.md)

## Archive

`archive/` contains superseded implementation plans and point-in-time test or
verification reports. They are retained as project history and are not current
requirements or authoritative behavior documentation.
