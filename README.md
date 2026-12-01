# Codex Memory Guard

Find out how much memory Codex Desktop and its local tools use. Preview older instances of the same tool, share an aggregate report, or clean up instances you have finished using.

The plugin runs locally with the Python standard library. Installing it adds a Codex skill. The background watcher and the shared MCP server are optional.

## Run it

Download and extract a tagged release. From the extracted directory, use Python 3.11 or later.

```sh
python scripts/codex_memory_guard.py audit
python scripts/codex_memory_guard.py reap
```

`audit` shows process counts and memory use. `reap` previews candidates and estimates their private working set. A duplicate can still serve an open chat while using no CPU. Review the server names and finish any work that depends on them before applying cleanup.

To install the skill in your local Codex profile, run the following command from the release directory.

```sh
python scripts/codex_memory_guard.py install
```

Open a local Codex chat and send **“Use codex-memory-guard to audit memory and preview duplicate tool processes.”** To use the CLI without installing the skill, run commands directly from this checkout.

## Common operations

| Command | Result |
| --- | --- |
| `audit --share` | Produces aggregate JSON suitable for a public issue. |
| `audit --json` | Includes local process IDs and tool names for diagnosis. Omits raw command lines. |
| `reap --servers sample-tools` | Previews older groups for the named server. Replace the example with a name from your audit. |
| `reap --servers sample-tools --apply` | Checks CPU activity before stopping eligible older processes. Keeps the newest instance by default. |
| `doctor` | Inspects configured launchers for avoidable wrappers. |
| `doctor --fix-npx` | Uses available local Node entry points and backs up the configuration before rewriting it. |
| `watch start` / `watch status` / `watch stop` | Starts a preview-only background watcher, inspects its last cycle, or stops it. |

Prefix each command with `python scripts/codex_memory_guard.py`. A watcher started with `watch start --apply` can terminate processes on subsequent checks. Stop an existing watcher before changing its mode. The default minimum age is ten minutes. Age and CPU activity cannot establish whether a chat has released its connection.

## Share a report

```sh
python scripts/codex_memory_guard.py audit --share
```

The share report contains the plugin version, process and tool-group counts, and aggregate memory sizes. Detailed local reports can identify tools by name and process ID. Keep raw configuration, backups, logs and multiplexer state on your machine.

The plugin has no telemetry endpoint. The audit, cleanup preview and share report run locally. Optional package installation through npm and the tools you configure can contact their own services. When you send a report to a chat or post it to GitHub, you choose its destination.

## Share one local tool between clients

For clients that should use the same server, workspace and credentials, the optional multiplexer can keep one stdio process running. Connected clients share backend state and may receive backend notifications. Give separate processes to clients that need separate account, browser or workspace state.

```sh
python scripts/codex_memory_guard.py mux enable sample-tools
python scripts/codex_memory_guard.py mux enable sample-tools --apply
python scripts/codex_memory_guard.py mux status
python scripts/codex_memory_guard.py mux disable sample-tools --apply
```

The first command previews the change. Applying it saves the original launcher locally so it can be restored. The daemon listens on loopback. The registry can contain original arguments, and the daemon state contains a local access token. New mappings read environment values from the Codex configuration when the backend starts. Store state and configuration backups in a directory private to your OS account. On Windows, newly created private files inherit the directory's access controls.

## Platforms and tests

Windows reports private working set when performance counters are available. It falls back to working set for processes without those counters. The POSIX collector uses resident memory as an approximation. Compare readings taken on the same platform.

```sh
python -m unittest discover -s tests -v
python scripts/codex_memory_guard.py --version
```

## Releases

Releases use semantic versions, an annotated Git tag of the form `vMAJOR.MINOR.PATCH`, and an English changelog. The CLI and plugin manifest must agree. Each release includes a source ZIP and its SHA-256 checksum. The public history starts at 2.0.0 because this release changes report fields and the default behavior of the background watcher. [Changelog](CHANGELOG.md)

Distributed under the MIT License. [License](LICENSE)
