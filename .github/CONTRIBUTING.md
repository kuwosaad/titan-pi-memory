# Contributing to Titan Memory

Thanks for helping improve Titan. This repository is the canonical source for the
engine, agent adapters, CLI packaging, and BB explorer, so changes land here first.

## Before you start

- Search [existing issues](https://github.com/kuwosaad/titan-pi-memory/issues)
  before filing a new one.
- For larger changes, open an issue first so the approach can be agreed on.
- Read [AGENTS.md](../AGENTS.md) for repository boundaries and
  [CONTEXT.md](../CONTEXT.md) for the core vocabulary (Memory, Scene, namespaces).

## Development setup

Requirements: Python 3.10+, Node.js 20+, and npm.

```bash
git clone https://github.com/kuwosaad/titan-pi-memory.git
cd titan-pi-memory
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install --no-deps -e .
pip install pytest pytest-asyncio tomli
```

## Running checks

Run the checks for the surface you changed:

```bash
# Python regression tests
python -m pytest -q

# After changing the engine or native runtime launcher
python3 tools/release/sync_plugin_runtime.py

# BB explorer
python3 -m unittest tests.test_graph_explorer
cd integrations/bb_titan_memory_plugin && npm ci --ignore-scripts && npm run check
```

CI runs the suite on Linux and macOS with Python 3.10 to 3.13 for pull requests.
Pushes to `main` and tags also run the full Windows suite.

## Ground rules

- Keep each agent's writes inside its own `~/.titan/agents/<agent>` namespace.
  Cross-agent reads must keep source identity.
- Never run mutation tests against real user memories. Use isolated fixtures.
- Don't commit local data, credentials, or generated artifacts.
- Keep pull requests focused; one logical change per PR.

## Pull requests

1. Branch from `main`.
2. Add or update tests for behavior changes.
3. Make sure CI passes.
4. Describe what changed and how you verified it (the PR template will prompt you).

By contributing, you agree that your contributions are licensed under the
[Apache 2.0 license](../LICENSE).
