# titan-memory-cli

Install the `titan` command with npm.

Titan Memory is a local-first memory runtime for coding agents. This npm package gives Codex and other agents a `titan` command without requiring a PyPI install.

## Install for Codex

Run one command:

```bash
npx -y titan-memory-cli@latest setup codex
```

That command opens local browser onboarding to choose models and configure keys, then sets up Titan and the Codex plugin. Use `--no-browser` to print the local onboarding URL, or `--terminal` for terminal prompts. Automated setup can use `--non-interactive`; `--dry-run` and `--verify` retain their existing behavior.

Then do the one manual safety step Codex requires:

```text
open Codex
/hooks
approve Titan Memory
```

## Install for Hermes Agent

The package includes a native Hermes Agent plugin for automatic turn capture,
MCP recall, and source scenes. After installing the CLI globally, find its setup
guide at `$(npm root -g)/titan-memory-cli/runtime/integrations/hermes_titan_plugin/README.md`.
Use `titan graph --agent hermes --open` to browse captured memories.

## Install the CLI globally

Optional, if you want `titan` available on your PATH:

```bash
npm install -g titan-memory-cli
```

Verify:

```bash
titan --help
titan codex list-tools
```

On first run, the wrapper copies the bundled runtime and installs its Python dependencies in a versioned virtual environment:

```text
~/.titan/runtime/versions/<version>/.venv
```

The active runtime pointer is `~/.titan/runtime/current.json`; the previous
pointer is retained at `~/.titan/runtime/previous.json` for rollback. The
bundled Codex marketplace is kept at `~/.titan/codex-marketplace` so MCP does
not depend on an npm cache.

If you used `TITAN_NPM_VENV` with version 0.1.x, use `TITAN_RUNTIME_HOME` to
choose the parent directory for managed runtimes. To use a Python environment
you manage, set `PYTHON` to its interpreter and set `TITAN_NPM_NO_VENV=1`.

Codex requires manual hook trust. Titan does not bypass Codex's `/hooks` safety gate.

## Compact memory reads

The MCP server keeps its existing response format by default. For shorter
memory cards and scene transcripts, set `TITAN_MCP_READ_FORMAT=cards` in the
server environment and restart it. The MCP `doctor` tool reports the active
format. `get_scene_context` with `detail="full"` still returns the full record.

## Storage

Codex memory is isolated by default under:

```text
~/.titan/agents/codex
```

## Environment variables

- `TITAN_NPM_NO_VENV=1`: run with system Python instead of the managed venv
- `TITAN_RUNTIME_HOME`: override the managed runtime directory
- `PYTHON`: choose the Python executable used to create the venv

## Links

- Canonical source: https://github.com/kuwosaad/titan-pi-memory
- Codex plugin: https://github.com/kuwosaad/titan-pi-memory/tree/main/integrations/codex_titan_plugin
- License: Apache-2.0
