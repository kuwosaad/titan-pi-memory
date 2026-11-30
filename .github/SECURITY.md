# Security policy

## Supported versions

Security fixes are applied to the latest release of each distribution
(`titan-pi-memory`, `titan-memory-cli`, and the agent plugins in this repository).

## Reporting a vulnerability

Please **do not** open a public issue for security problems.

Report vulnerabilities privately through
[GitHub security advisories](https://github.com/kuwosaad/titan-pi-memory/security/advisories/new).
Include steps to reproduce, the affected version, and the potential impact.

You should get an initial response within a few days. Once a fix is ready, we'll
coordinate disclosure with you and credit you if you'd like.

## Scope notes

Titan stores memories locally, but extraction and embedding requests may be sent
to the provider you configure. Issues where captured content leaks beyond the
configured providers, or where one agent can write to another agent's namespace,
are in scope.
