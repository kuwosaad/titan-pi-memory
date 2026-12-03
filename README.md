<p align="center">
  <img src="assets/titan-banner-geometric.png" alt="Titan Memory" width="960" />
</p>

<h1 align="center">Titan Memory</h1>
<p align="center"><strong>Local-first multi-agent memory for coding agents.</strong></p>

<p align="center">
  <a href="https://github.com/kuwosaad/titan-pi-memory/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/kuwosaad/titan-pi-memory/tests.yml?branch=main&style=flat-square&label=tests" alt="Tests" /></a>
  <a href="https://www.npmjs.com/package/titan-pi-memory"><img src="https://img.shields.io/npm/v/titan-pi-memory?style=flat-square&color=7c3aed&label=npm" alt="npm version" /></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.10+" />
  <a href="docs/benchmarks/longmemeval-s.md"><img src="https://img.shields.io/badge/LongMemEval--S-97.2%25-db2777?style=flat-square" alt="LongMemEval-S 97.2% (dev set)" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/github/license/kuwosaad/titan-pi-memory?style=flat-square&color=64748b" alt="License" /></a>
</p>

<p align="center">
  <sub><b>Works with</b> &nbsp; Pi · Codex · Claude Code · OpenCode · Grok · Hermes Agent · BB</sub>
</p>
<p align="center">
  <a href="#benchmarks">Benchmarks</a> ·
  <a href="#get-started">Get started</a> ·
  <a href="#use-titan">Usage</a> ·
  <a href="#explore-your-memory-in-bb">BB explorer</a> ·
  <a href="#configuration-and-data">Configuration</a> ·
  <a href="#development">Development</a>
</p>

Titan Memory is a local-first memory layer for coding agents. It saves useful
knowledge from your work—decisions, bugs, constraints, preferences, and
outcomes—so your agents can find it again later. Ask what you changed last week,
recover the reasoning behind a decision, or pick up a project with a different
agent.

Adapters connect **Pi, Codex, Claude Code, OpenCode, Grok, and Hermes Agent**. Each agent writes
to its own local memory store; recall can search across them. A separate **BB
plugin** lets you explore those memories visually beside your chat.

## Benchmarks

On LongMemEval-S (500 questions), Titan's R5 memory pipeline fed eight reader
models:

<p align="center">
  <img src="assets/benchmarks/longmemeval-s-readers.svg" alt="Bar chart of LongMemEval-S accuracy for eight reader models using Titan R5 memory. Rubric accuracy: Claude Opus 5.5 97.2%, Gemini 4 Neon 96.0%, Claude Sonnet 5.5 93.6%, GPT-6.2 Sol 93.4%, DeepSeek V4.1 Flash 91.8%, GLM 5.3 91.6%, Claude Haiku 5.5 91.0%, GPT-6.1 Terra 89.6%." width="900" />
</p>

The top four readers by rubric accuracy:

| Reader | Rubric accuracy |
| --- | --- |
| Claude Opus 5.5 | 97.2% |
| Gemini 4 Neon | 96.0% |
| Claude Sonnet 5.5 | 93.6% |
| GPT-6.2 Sol | 93.4% |

> [!NOTE]
> Scored with the official rubric and one judge. **R5 was tuned on these same 500
> cases, so these are development-set results, not a held-out score.** See the
> [full LongMemEval-S report](docs/benchmarks/longmemeval-s.md) for all readers,
> speed, and method.

## What Titan does

- **Remembers useful work.** Supported adapters capture session activity. Titan
  extracts durable memories from it, rather than making every message a memory.
- **Finds knowledge by meaning.** Semantic search returns relevant memories with
  their source and available context.
- **Recovers the conversation behind a memory.** Scene references link memories
  to preserved messages and tool evidence. Older or incomplete scenes may have
  only partial evidence.
- **Connects your agents.** Recall can read other Titan namespaces while keeping
  each result's source identity. Writes stay with the active agent.
- **Makes memory inspectable.** Browse recent records, explore similarity graphs,
  and review evidence-backed pattern candidates.

### How it works

```mermaid
flowchart LR
    A["Coding agent<br/>Pi · Codex · Claude Code · ..."] -->|session activity| B[Capture adapter]
    B --> C[Extraction model]
    C -->|durable memories| D[("Local store<br/>~/.titan/agents/*")]
    D -->|semantic search| E[Recall + scene evidence]
    E -->|MCP tools| A
    D -.->|read-only| F[BB explorer]
```

Titan is local-first: memory stores live on your machine. Extraction and embedding
requests may go to an external provider, depending on your configuration.

## Get started

Install Titan through your agent, then choose your extraction and embedding providers.
The six capture plugins in this checkout include the memory engine. On first use,
Python 3.10+ (with venv and pip) installs the engine’s dependencies in a private
environment. Allow time for that download. Later starts reuse the environment.
The standalone Titan CLI is optional.

Use the source or local-package instructions in each guide to try this version.
Public registries and catalogs deliver the versions listed by those providers.

| Agent | First step |
| --- | --- |
| [Codex](integrations/codex_titan_plugin/README.md) | Add the local marketplace, install Titan Memory, and follow its setup skill. Approve its hooks in Codex for automatic capture. |
| [Claude Code](integrations/claude_titan_plugin/README.md) | Install Titan Memory from the local marketplace and choose a provider. |
| [Pi](tools/pi_extension/README.md) | Install the Pi package from this checkout, then run `/titan-setup`. The registry command `pi install npm:titan-pi-memory` installs the published version. |
| [Grok Build](integrations/grok_titan_plugin/README.md) | Install the local plugin and open its setup workflow before connecting MCP. |
| [Hermes Agent](integrations/hermes_titan_plugin/README.md) | Install and enable this plugin revision, then use the native connect command in your Hermes profile. |
| [OpenCode](integrations/opencode_titan_plugin/README.md) | Follow the instructions for your host version. The plugin guide covers current and classic OpenCode. |
| [bb explorer](integrations/bb_titan_memory_plugin/README.md) | Install the explorer to read the memories your agents have saved. |

To verify your installation, ask the agent to save a specific decision, restart the agent,
and ask it to recall that decision and show its source. The default MCP tool set includes
`query_memories`, `store_trace_packet`, `get_scene_context`, and `doctor`.
Set `TITAN_MCP_TOOL_PROFILE=full` on the MCP server to expose optional tools.

### Optional command-line tools

For diagnostics, scripting and administration from this checkout, install the Python
package into an isolated environment with `pipx install .`. Run `titan --help` to
see the available commands. See the [CLI guide](docs/pypi_titan_memory_cli.md).

## Use Titan

Ask your connected agent questions such as:

> What did we decide about authentication, and why?
>
> Find the bug we fixed last week and recover the original discussion.
>
> What constraints should I remember before changing the storage layer?

The agent uses Titan's recall and scene tools. Tool names and prefixes vary by
integration.

> [!TIP]
> Retrieved memories are historical evidence. Verify them against current code
> before acting on them.

MCP returns compact memory cards and scene transcripts by default. Set
`TITAN_MCP_READ_FORMAT=legacy` in the MCP server environment and restart the
server to use the earlier response format. The `doctor` tool reports the active
format. Call `get_scene_context` with `detail="full"` to get the complete stored
scene record.

The 1,000-character brief is opt-in with `TITAN_IO_BRIEF_CAP_1000=1`.
Cross-session links use `TITAN_IO_MEMORY_LINKS=1` on saves and
`TITAN_IO_RELATED_LINES=1` on reads. Enable `TITAN_IO_LEAN_STORE=1`
only where all readers support the `lean-1` store layout.

Treat memory IDs and scene IDs as opaque addresses. New scene-backed memories
use stable scene-qualified IDs so delayed extraction retries cannot collide
with another scene that reused a legacy turn number.

<details>
<summary><b>Pi slash commands</b></summary>


| Command | Purpose |
| --- | --- |
| `/titan-query <question>` | Search memories by meaning |
| `/titan-recent` | Browse recent memories |
| `/titan-save <note>` | Submit useful knowledge for storage |
| `/titan-status` | Check the runtime and memory store |
| `/titan-graph` | Open the browser memory graph |
| `/titan-dashboard` | Inspect memory and pipeline health in the terminal |
| `/titan-clusters` | Explore groups of related memories |
| `/memory-sync` | Start a guided import from local agent history |

</details>

Graph and setup pages ask for the username and password shown by Titan when they open. Graph passwords expire after 30 minutes and allow only graph access. The local HTTP API uses a private workspace token; other programs running as your user can still read that token and your Titan files. Graph servers accept only loopback hosts.

**Patterns** are proposed conclusions supported by multiple memories and scenes.
You can inspect candidates and explicitly accept or reject them. Automatic mining
is disabled by default; pattern discovery is a review workflow, not a promise
that Titan learns everything unattended.

**Memory Sync** imports distilled knowledge from local history. It is different
from federated recall, which reads existing Titan namespaces without copying
their memories. The sync workflow previews the import and requests approval
before its first write.

## Explore your memory in BB

The BB explorer puts a 3D memory graph beside your chat. Filter by agent, memory
type, search text, or date; hover for a preview and click for details. The graph
stays free of memory labels until you interact. Hide the memory list when you
want more visual space, or use numbered pages to browse matching records.

From a source checkout, with BB, Node.js/npm, and Python 3.10+ available:

```bash
cd integrations/bb_titan_memory_plugin
npm ci --ignore-scripts
npm run check
python3 scripts/install-local.py --install
```

Open **Titan Memory** from a BB thread’s panel actions. The explorer bundles its reader and uses Python on the target host.

The explorer reads existing data and stored embeddings. It does not capture
conversations, generate embeddings, or change memories. Its graph shows at most
**150 memories and 450 connections**; the list provides **50 records per page**.
Connections indicate similarity, not proven relationships.

Rendering pauses after interaction. The installer builds in an isolated release
directory before switching BB to it; use the same installer for updates.
See the [BB guide](integrations/bb_titan_memory_plugin/README.md) for host settings
and development details.

## Configuration and data

Titan uses two model roles:

| Role | Job | Default in this source tree |
| --- | --- | --- |
| Extraction | Turn captured evidence into useful memories | OpenCode Go / `deepseek-v4-flash` |
| Embedding | Represent memories and queries for semantic search | Ollama / `nomic-embed-text:v1.5` |

Extraction also has configurations for Gemini, OpenAI, OpenRouter, and Ollama.
Embeddings support Ollama and OpenAI. Installed versions and existing namespaces
may have different settings; inspect your agent's configuration before changing
it.

```text
~/.titan/agents/<agent>/
├── config/
│   ├── extraction_models.yaml
│   ├── embedding_models.yaml
│   └── settings.yaml
└── out/memories/memory_store.db
```

Select the provider in the relevant YAML file and supply its configured API-key
environment variable. Keep credentials out of source control. The
[extraction defaults](config/extraction_models.yaml) and
[embedding defaults](config/embedding_models.yaml) show the available backends.

Each agent owns its writes. Default federated recall searches valid namespaces
under `~/.titan/agents` and preserves `source_agent` so a memory can be traced
back to the right store and scene.

> [!IMPORTANT]
> **Local storage does not mean offline processing.** With cloud extraction,
> captured content is sent to that provider. With cloud embeddings, memory/query
> text is sent to the embedding provider. Capture scope varies by adapter;
> consult its privacy guide. Local Ollama backends are configurable for
> both roles.

Titan detects common credential formats, credential-shaped fields and some
high-entropy strings before capture and after extraction. It replaces detected
values with `[redacted]`; it cannot detect every secret or other sensitive data.
To block an entire capture when a credential is detected, set
`TITAN_SECRET_MODE=strict` in the environment **before starting the agent and
Titan**. Strict mode also drops extracted memories that contain detections.

Run `titan scan` to count possible credentials in the current agent's store,
or `titan scan --all` for the default agent directories. The scan reads memory,
scene, pattern and trace files without displaying matched values or editing the
store. Counts describe occurrences, so repeated evidence can be counted more
than once. Custom active database and spool paths are included; other agents'
custom paths are not discovered automatically. Review findings locally and do
not treat a clean scan as proof that a store has no secrets.

Capture and extraction are separate steps. A connected plugin does not guarantee
that new memories are being extracted: missing credentials, unavailable models,
quality gates, or failed processing can prevent storage. Start with the agent's
status/doctor command when something is missing.

## Development

This repository owns the shared engine, adapters, CLI distributions, and BB
explorer. The name `titan-pi-memory` reflects its Pi package; Pi is one integration
of the same engine.

| Path | Contents |
| --- | --- |
| `app/` | Storage, capture processing, extraction, retrieval, graphs, and API |
| `entrypoints/` | HTTP and MCP servers |
| `tools/pi_extension/` | Pi extension and workflows |
| `tools/cli/` | Python CLI |
| `integrations/` | Agent plugins and BB explorer |
| `packages/titan-memory-cli/` | npm CLI wrapper and bundled runtime packaging |
| `config/` | Default model and runtime settings |
| `tests/` | Python regression tests |

Start with the [documentation index](docs/README.md). Read
[AGENTS.md](AGENTS.md) for repository guidance and the relevant integration's
README for its checks. The BB explorer's focused checks are:

```bash
# From the repository root
python3 -m unittest tests.test_graph_explorer

# From the BB plugin directory
cd integrations/bb_titan_memory_plugin
npm ci --ignore-scripts
npm run check
```

After changing the engine or the native runtime launcher, run
`python3 tools/release/sync_plugin_runtime.py`. This regenerates the six native
plugins’ identical engine archives and launcher copies. CI checks their contents
against the source. The bb explorer ships only its read-only Python bridge.

The Pi npm package, standalone npm CLI, and Python CLI have separate packaging
paths. See [repository ownership](docs/repository-ownership.md) and the
[CLI distribution guide](docs/pypi_titan_memory_cli.md) before preparing a release.

## Contributing

Contributions are welcome. Read the [contributing guide](.github/CONTRIBUTING.md)
before opening a pull request, and report security issues privately as described
in the [security policy](.github/SECURITY.md).

## Links

[Pi package](https://www.npmjs.com/package/titan-pi-memory) ·
[CLI package](https://www.npmjs.com/package/titan-memory-cli) ·
[Documentation](docs/README.md) ·
[Issues](https://github.com/kuwosaad/titan-pi-memory/issues) ·
[Apache 2.0 license](LICENSE)
