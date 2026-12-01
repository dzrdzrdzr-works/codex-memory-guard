# Changelog

## 2.0.0 — 2026-12-01

First public release. Version 1.0.0 was a local predecessor.

### Changes from 1.0.0

- `audit --share` produces aggregate JSON for public reports. Detailed audit JSON omits raw process command lines.
- Launcher and multiplexer reports omit original commands, arguments and environment values. New multiplexer mappings read environment settings from the local Codex configuration.
- The watcher previews by default. Starting it with `--apply` explicitly enables cleanup. An older, idle process may still be serving a chat.
- Cleanup skips groups with incomplete CPU readings. Multiplexer state and configuration backups use private temporary files. Windows inherits access controls from the containing directory.
- The source distribution includes an English skill, usage guide, unit tests and an MIT license.

### Upgrading a local installation

Stop an existing 1.0.0 watcher or multiplexer before switching versions. If you use the multiplexer, restore the original launchers with the old version first. Install from the extracted 2.0.0 directory, review the new preview, then enable the mappings you need. Keep any old backups and registry files private.
