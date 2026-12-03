# Titan Memory for Hermes Agent

Titan captures successful text turns on Hermes Agent's standard runtime.
Titan turns those exchanges into searchable memories with source scenes.
The plugin works alongside Hermes' built-in memory. Hermes' optional
Codex app-server runtime supports on-demand Titan recall through MCP.

## Connect your profile

Use Hermes Agent 0.23.4 or later, Git, and Python 3.10 or later with venv and pip.
Install and enable Titan from the Hermes catalog:

```bash
hermes plugins install titan-memory --enable
hermes titan-connect --configure-providers
```

Catalog releases before 0.2.0 use the earlier setup. To install a specific
revision outside the catalog, pass the official repository and a full commit
SHA to Hermes. Set `revision` to the GitHub commit you want to install:

```bash
hermes plugins install 'https://github.com/kuwosaad/titan-pi-memory#integrations/hermes_titan_plugin' \
  --ref "$revision" --enable
```

Use Hermes' `-p NAME` flag for both commands to set up a named profile.

The connection command prepares the runtime, opens provider setup, configures the
profile's local `titan-memory` MCP server and grants this plugin permission to
call it. Use `hermes titan-connect` if you already configured your providers.
On first run, Titan fetches the source at the exact commit Hermes installed,
then installs the pinned, hash-checked wheels in `requirements.lock.txt` into a private
environment under `~/.titan/plugin-runtimes/hermes`. Later launches reuse that
environment. Restart the chat or gateway when setup finishes. OpenCode Go
extraction needs a credential and the default
Ollama embedding model must be available locally. Provider setup offers other
choices.

The default profile uses the `hermes` Titan store. A named profile uses
`hermes-<profile>`, and custom Hermes homes have separate stores. Supply
`--agent NAME` to select an existing Titan store. Leave `TITAN_HOME` unset
for automatic store separation. On upgrade, the command preserves the store
from the previously documented `titan mcp --agent NAME` configuration,
including entries that use the absolute path from `command -v titan`.
If you already configured a custom MCP endpoint, the command asks you to
review that setting before adding a grant.

## Data and permissions

The plugin sends the current prompt and final reply to the configured local
Titan MCP server after Hermes confirms the turn succeeded. Attachments,
tool data, and conversation history stay in Hermes. Failed, interrupted,
and policy-vetoed turns are discarded. Before the MCP call, the plugin replaces
credentials it recognizes with `[redacted]`, using the same patterns as Titan.
It then caps the prompt and the reply at 12,000 characters each. Redaction
runs before the cut, so the cut cannot leave part of a recognized credential
for Titan to miss. Credentials in unrecognized formats are not redacted.

Hermes starts the installed plugin's managed MCP subprocess. Titan saves traces,
source scenes, and extracted memories under the selected agent's Titan
directory. Titan's own extraction and embedding settings determine which
text goes to external providers. For example, OpenCode Go receives text
for extraction and local Ollama handles embeddings. Provider keys are
managed by Titan. The plugin does not read credential files or send
telemetry.

Hermes waits for capture during turn finalization. The MCP request uses a
ten-second timeout. A failed call produces a warning and Hermes still
returns the reply. That turn is not retried, so check the Hermes log for
`Titan capture` warnings if a memory is missing.

## Check capture and recall

1. Run `hermes plugins list` and confirm `titan-memory` is enabled. Restart the
   Hermes chat or gateway after editing the configuration.
2. Give Hermes a concrete decision to remember. In a new conversation, ask it
   to look up the decision using Titan. The `query_memories` tool returns scene
   references that Hermes can expand through `get_scene_context`. If the
   memory is missing, check the Titan MCP `doctor` tool for provider settings.
3. Ask Hermes to open the returned source scene and check the original exchange.

To disable automatic capture, remove `titan-memory` from `plugins.enabled`.
Keep the MCP server entry if you still want on-demand recall.
