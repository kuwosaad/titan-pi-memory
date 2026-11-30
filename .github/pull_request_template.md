## Summary

<!-- What does this change and why? Link related issues (e.g. Closes #123). -->

## Surface

- [ ] Engine (`app/`, `entrypoints/`)
- [ ] Agent adapter / plugin (`integrations/`, `tools/pi_extension/`)
- [ ] CLI / packaging
- [ ] BB explorer
- [ ] Docs only

## Verification

<!-- Commands you ran and what you checked by hand. -->

- [ ] `pytest` passes
- [ ] Ran `python3 tools/release/sync_plugin_runtime.py` if the engine or launcher changed
- [ ] Tests use isolated fixtures, not real memories
- [ ] No credentials, local data, or generated artifacts committed
