# DSH example initialization

Repository deployment imports public SpatialForge conversations via the `benchforge-examples` Host plugin.
Both generators and legacy profile upgrade entry points install this plugin; standard Clients do not hold import logic.

| File | Responsibility |
| --- | --- |
| `example/SpatialForge/bootstrap.json` | Stable identity, archive paths, migratable legacy path roots, and actually delivered artifacts |
| `src/dsh/examples/archive.mjs` | Fully read multi-frame Zstandard archives, invoke the DSH validator, migrate paths, and append current presets and permissions |
| `src/dsh/examples/bootstrap.mjs` | Install an independent workspace, import via persistent handles, resume interrupted initialization, and register the workspace |
| `src/dsh/examples/host.mjs` | Declares Host dependencies, configuration, domain import receipts, and resource cleanup |

Follow Host, session, and business storage boundaries per 'DSH-Preset Capabilities and Writing Specifications':

- Use `sessionPersistence.create/open/append/flush/close`; do not guess or directly write to the DSH session directory.
- Use `workspaceRegistry.create/attachSession` to establish workspace ownership with session header validation.
- After the archive is fully persisted, use `sessionProjectionCache.coldSnapshot` to publish sidebar titles and non-empty summaries; no need to open the session or start the Agent first. For existing import receipts, update the summary once without modifying conversation history.
- `storageDomain` stores one-time import receipts; after completion, it avoids repeatedly reading large archives, prevents duplicate imports, and does not restore user-deleted examples.
- Import only external archive copies. Original archives remain unmodified; existing commit history in the target session is not overwritten; failed retries only complete prefixes verified for consistency.
- Validate the complete archive and manifest files before import. Files are placed only in this instance's isolated example directory, without overwriting existing user directories.
- Finally, append the current `benchforge` preset, current working directory, and `workspace-write`/`ask` permissions to avoid inheriting full permissions from the old machine.
- Declare actually copied example artifacts via standard `deliverables/presented` events; existing artifact projections and Remote handle display.
- Do not create running Agents, replay tool side effects, or treat example imports as new production or acceptance successes.

Regression entry points: `node --test src/dsh/examples/*.test.mjs` and `python -m unittest discover -s tests -p test_dsh_presets.py`.
Deployment acceptance requires a real JSONL persistence backend: new instances list non-empty examples, sessions are openable, artifacts are readable, and only one copy remains after restart.
