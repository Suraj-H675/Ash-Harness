# Permissions And Managed Policy

Ash resolves every tool call through a fail-closed permission engine. The
effective decision uses this order:

1. Managed deny rules.
2. User deny rules.
3. Fail-closed modes such as `plan` or `dry_run`.
4. Managed ask rules.
5. User ask rules, read-only defaults, user allow rules, then the active mode.

Managed rules are administrator-owned. Users can inspect them with:

```bash
ash permissions status --json
```

They cannot edit them from `ash permissions`, project configuration, plugins,
or interactive session approvals. A malformed managed file prevents startup
rather than silently ignoring the restriction.

## Limit file reads in a fixture workspace

From the fixture root, an owner can set a strict boundary for `read_file` and
each entry of `read_files`:

```bash
ash permissions deny read_file --except-files README.md src/logic.py
```

Start the fixture session **after** setting the rule. Give the model the exact
workspace-relative names: absolute paths, alternate spellings and symlinks do
not qualify. Each listed path must still be a single-link regular file inside the
executing workspace; the reader checks the opened file as well as the path.
A worker in a different checkout does not inherit access to same-named files.
This rule is a denial, not a grant: an existing deny or ask still applies. Multiple boundaries intersect. It persists for this workspace across
fresh or resumed runs until its rule ID is removed; it is not a one-turn flag.

This limits **only these file-reading tools**, not search, shell, plugins,
delegation or instructions already included in a prompt. Constrain the other
tools separately when preparing a fixture. Without this rule, normal read
behavior is unchanged.

## Interactive Approvals

In the interactive terminal UI, Ash keeps the requested tool arguments and any
edit diff visible while presenting a compact selector for the common decisions:

- **Allow once** — approve only the current request.
- **Allow this scope for session** — allow matching safe arguments until the
  current Ash session ends.
- **Deny** — reject only the current request.
- **Deny and guide Ash** — reject the request and provide corrective feedback.
- **More approval options…** — open the less common persistent or broader
  permission choices.

Use the arrow keys and Enter to choose. If the approval preview shows a PgUp
hint, use Page Up to review more of the request in the transcript before
deciding. Use Ctrl+End to return to the latest output. Scrolling does not
change the selected approval option. Normal conversation interaction remains
terminal-native: selection, copy, wheel scrolling, links, and context-menu
behavior are not routed through Ash's transcript renderer.

A deny for a whole tool also hides that tool from the model's available tool
list and tool search. A deny on particular arguments still leaves the tool
available for other requests. The policy is enforced again at dispatch even
if a model requests a tool it saw before a rule changed.

The advanced selector retains Ash's explicit permission scopes: allow a tool
for the session, persist an exact project scope, edit and persist an exact
scope, persist an exact deny, and (for `run_command`) persist a verified command
prefix. Limited terminals and screen-reader mode use the equivalent text prompt
instead of the retained selector.

## Policy Locations

Place one or more JSON files in the platform policy directory:

- Linux: `/etc/ash/policy`
- macOS: `/Library/Application Support/Ash/policy`

WSL2 is an experimental, unverified route using the Linux policy path. Do not
infer verified WSL2 policy enforcement from Linux-only tests. Native Windows is
not supported.

Each file uses the same versioned schema as `permission-grants.json`, but keys
workspaces by canonical absolute path. For example:

```json
{
  "version": 3,
  "workspaces": {
    "/srv/app": [
      {
        "id": "managed-web-deny",
        "effect": "deny",
        "tool": "web_fetch",
        "matches": []
      }
    ]
  }
}
```

The `id` must be unique within each workspace. Files load in lexical filename
order; if two files use the same `id` for that workspace, the later file wins.
Keep at most 16 files in the directory. Ash reads only regular files and fails
closed if any unreadable or invalid policy is present.

## User Rules

Users can persist scoped rules for the current workspace:

```bash
ash permissions deny write_file --exact 'file_path=".env"'
ash permissions allow run_command --command-prefix pytest
ash permissions allow write_file --path-prefix file_path=docs --suffix file_path=.md
ash permissions allow read_file --path-glob 'file_path=packages/*/README.md'
ash permissions allow web_fetch --domain url=api.example.com
ash permissions remove RULE_ID
ash permissions clear --yes
```

Clear removes all saved user rules for the current workspace, including allow,
ask and deny rules. Managed policy stays in place. Inspect
`ash permissions status` first, and use `--yes` only when you intend to skip the
confirmation prompt.

Command-prefix matching accepts only simple commands. Compound commands,
redirection, substitution, and ambiguous quoting require exact approval so a
prefix grant cannot hide an unrelated command.

Multiple matchers in one rule are AND-combined, including multiple constraints
on the same argument. `--path-glob` matches the entire normalized workspace path
using only `*` (zero or more characters, including `/`) and `?` (exactly one
character); absolute, backslash, or traversal patterns are rejected. Domain rules
are least-privilege: `example.com` matches only that hostname, while
`*.example.com` matches subdomains but not the apex.
