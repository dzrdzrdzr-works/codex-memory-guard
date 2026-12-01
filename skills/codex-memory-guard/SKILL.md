---
name: codex-memory-guard
description: Inspect Codex Desktop memory and duplicate local MCP processes, prepare aggregate diagnostics, and manage optional cleanup, launcher optimization, and monitoring.
---

# Codex Memory Guard

Find the plugin root two directories above this skill directory. Run `python <plugin-root>/scripts/codex_memory_guard.py` followed by the appropriate command. All commands run on the local host.

## Diagnose or share

- Run `audit` for a local breakdown and `reap` for a cleanup preview.
- For a public issue, a report to share, or a request for aggregate usage, run `audit --share`. Use its JSON directly.
- Detailed diagnostics can contain tool names, process IDs and local paths. Keep command lines, environment values, configuration backups, and daemon state out of messages and attachments.
- Describe preview estimates as estimates. When measuring an actual cleanup, compare the target process group before and after the action.

## Clean up

Preview first. Apply cleanup only when the user asks to close the selected older instances. Use `reap --servers <name> --apply` to limit the operation. Keep the default age and newest-instance protections unless the user specifically requests a different setting. An idle tool can still have a live chat connection. The reaper cannot verify that a connection has been abandoned.

## Other commands

- `doctor` inspects launcher configuration. `doctor --fix-npx` rewrites eligible launchers and creates a local backup. Apply edits only when requested.
- `watch start` monitors in preview mode. `watch status` shows the latest cycle. `watch stop` ends the watcher. Starting with `--apply` permits recurring process termination and requires an explicit request.
- `mux enable <name>` previews a shared launcher. Add `--apply` to enable it, or use `mux disable <name> --apply` to restore the original launcher. Share a backend only when its clients should share the same data and account context.
