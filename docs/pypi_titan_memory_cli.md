# titan-memory-cli (canonical distribution)

Titan Memory CLI and local-first memory runtime for coding agents.

The canonical source for this CLI, the engine it launches, the Codex adapter,
tests, and release configuration is [`titan-pi-memory`](https://github.com/kuwosaad/titan-pi-memory).
Pi is one adapter/package in that source tree, not a separate ownership
boundary. Older Titan checkouts and the standalone
[`titan-memory-cli`](https://github.com/kuwosaad/titan-memory-cli) repository
are compatibility distributions.

This package installs the `titan` command used by Titan integrations, including the Codex plugin. The standalone `titan-memory-cli` checkout is a compatibility/recovery distribution, not a release authority.

## Source and release authority

All future engine and shared-adapter changes originate in the canonical
[`titan-pi-memory`](https://github.com/kuwosaad/titan-pi-memory) repository.
The public `titan-memory-cli` name is retained, but npm and PyPI are separate
distributions with separate build and publish paths:

- **PyPI:** the repository-root `pyproject.toml` owns the Python distribution.
  Build it from the repository root; do not use the nested npm package to
  create or publish Python artifacts.
- **npm:** `packages/titan-memory-cli/package.json` owns the npm distribution.
  Its `prepack` step generates the bundled runtime before package checks.

The standalone checkout is compatibility/recovery material. Do not publish it
or maintain a second hand-written runtime there. Generate a compatibility sync
only when a real consumer requires one.

### npm trusted publishing

The workflow `.github/workflows/release.yml` publishes only stable versions,
one package per tag. It checks that the tag matches the package manifest and
that the tagged commit is on `main`, then builds and audits the exact tarball
in a job without publishing credentials. A separate approved job verifies its
hash and publishes it without running package lifecycle scripts, requesting
npm provenance. It does not publish pull-request or prerelease tags. The two tag
formats are `titan-pi-memory-vX.Y.Z` and `titan-memory-cli-vX.Y.Z`.
Publishing a tag starts a real release, so create and push it only after review
and release approval. Bump the relevant manifest to an unpublished version on
`main` first. Existing published versions cannot be republished, and the
existing `titan-memory-cli-v0.2.0` tag does not trigger this new workflow.

Before the first release:

1. Merge the reviewed workflow and hardened `opencode.yml` to `main`. Protect
   `main` and create GitHub tag rules restricting creation, update and deletion
   of `titan-pi-memory-v*` and `titan-memory-cli-v*` to trusted maintainers.
   These rules matter because a tag can select the workflow code it runs.
2. In GitHub repository **Settings → Environments**, create `npm-publish`.
   Add the repository owner as a required reviewer. Leave self-review enabled if
   the owner is the sole maintainer, and disable administrator bypass. Under deployment branches
   and tags, select **Selected branches and tags** and add tag rules for both
   patterns above. Save. Review the source and tag before approving each run.
   Configure this before any release tag is pushed: a workflow can create a
   missing environment automatically without protection rules.
3. On [npmjs.com](https://www.npmjs.com/), sign in, open profile picture →
   **Account → Two-Factor Authentication → Enable 2FA**, confirm the password,
   choose a method and finish setup. Save the recovery codes somewhere secure
   apart from the second-factor device. See [npm's 2FA instructions](https://docs.npmjs.com/configuring-two-factor-authentication/).
4. When ready to make the first release within two days, open each package page, then **Settings**:
   [titan-pi-memory](https://www.npmjs.com/package/titan-pi-memory) and
   [titan-memory-cli](https://www.npmjs.com/package/titan-memory-cli).
   Under **Trusted Publisher**, choose **GitHub Actions** and enter:
   organization or user `kuwosaad`, repository `titan-pi-memory`, workflow
   filename `release.yml`, environment `npm-publish`. Select **Allow npm
   publish**; no dist-tag permission is needed. Save each configuration.
   The workflow must already exist on GitHub. A configuration expires if its
   first successful publish does not occur within two days. If it expires,
   delete it and recreate it. See [npm's trusted publishing guide](https://docs.npmjs.com/trusted-publishers/).
5. For each package under **Settings → Publishing access**, select **Require
   two-factor authentication and disallow tokens**, then **Update Package
   Settings**. Remove obsolete publishing tokens after checking they are not
   needed elsewhere. Do not add an npm token to this workflow.

After approval, create and push the matching tag on the reviewed `main` commit,
then approve the `npm-publish` environment in GitHub Actions. A successful
trusted publish from this public repository generates provenance linking the
publish job to the workflow and source. The attestation does not independently
prove the separate build job or the checks it performed. Verify the
published version and its provenance on npm, and install the exact new version
in a disposable project and run `npm audit signatures`. This workflow cannot
validate npm settings or prove provenance until an actual release succeeds.

The owner-only OpenCode trigger is retained but agent execution is disabled.
The former action downloaded an unpinned executable and used a mutable cache
action. Its `opencode github run` command also attempts to write a reaction
before running, so read-only GitHub permissions are not sufficient. Restoring
it needs a separately reviewed, pinned integration and an explicit decision
about its GitHub permissions and access to model-provider credentials.

### Canonical PyPI path

For a Python release, update the version in the repository-root
`pyproject.toml`, build from the repository root, and review the resulting
artifacts independently of the npm package:

```bash
cd /path/to/titan-pi-memory
python -m build
python -m twine check dist/*
# After the reviewed source/tag and separate PyPI approval:
python -m twine upload dist/*
```

Do not use `npm version` or `npm publish` for the PyPI distribution. The
standalone checkout is not authorized to publish either distribution.

## Install

The Python distribution is not yet published on PyPI. Use the npm wrapper, or
install from the root of a source checkout:

```bash
npm install -g titan-memory-cli
# or, from a source checkout:
pipx install .
```

Verify:

```bash
titan --help
titan codex list-tools
```

## Codex plugin install and repair

After installing the CLI, use its setup entrypoint:

```bash
npx -y titan-memory-cli@latest setup codex
titan codex verify
```

Interactive setup opens a local browser page for model and API key configuration.
Use `titan setup codex --no-browser` to print its URL, or add `--terminal` to
use terminal prompts. `--non-interactive`, `--dry-run`, and `--verify` continue
to use the existing command-line flow.

If the local plugin registration needs repair, run:

```bash
titan codex reinstall-plugin
```

Then open Codex and check:

```text
/plugins
/mcp
/hooks
```

Codex requires manual hook trust. Titan does not bypass Codex's `/hooks` safety gate.

## Local storage

By default, Codex memory is isolated under:

```text
~/.titan/agents/codex
```

Passive hook traces are stored under:

```text
~/.titan/agents/codex/traces
```

Codex writes only to its `codex` namespace. Its default recall path is a
read-only federation over every valid namespace discovered under the shared
Titan root; missing, invalid, and unreadable namespaces are skipped. Codex
retains write isolation even when it reads another agent's memories. In a live
Codex session, the MCP recall tools use this federation by default; writes,
settings, neural state, and passive hook traces remain Codex-only.

## Useful commands

```bash
titan mcp --agent codex
titan setup codex --verify
titan codex doctor
titan codex reinstall-plugin
titan codex list-tools
```

Codex hook trust is intentionally manual. Open Codex, inspect `/hooks`, and
trust the Titan hook only if you want passive capture. CLI verification cannot
prove that the live Codex session has loaded MCP tools or trusted hooks; also
check `/mcp` and `/hooks` in that session.

## Links

- Codex adapter/plugin source: https://github.com/kuwosaad/titan-pi-memory/tree/main/integrations/codex_titan_plugin
- Titan repository: https://github.com/kuwosaad/titan-pi-memory
- License: Apache-2.0
