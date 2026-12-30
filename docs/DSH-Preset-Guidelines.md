# DSH Agent preset capabilities and writing specifications

This document is based on DeepSeek Harness (DSH) `0.2.2-rc.3`, corresponding to upstream source commit `39163dd30f`. Examples are based on the Web profile of this version; dependency differences for other profiles are noted below. [DSH Upstream Source](https://github.com/deepseek-ai/deepseek-harness/tree/39163dd30f703a79079e2d2446545cff3c453738)

**A preset can combine Agent prompts, context, tools and executors, Skills, MCP, user commands, event policies, planning and compression, sub-Agents, and workflows, and can also run custom isolated services.** The same bundle can also contribute host services and Web interfaces, allowing the interface to change based on the preset ID used by the session. The preset's capability scope is determined by the plugin interface, so the inventory is bounded by **mounting mechanisms, actual assembly of built-in presets, and documented extension points**. Third-party plugins integrate using the same mechanisms; placement is determined by whether their services and events support scoping. [Preset Capability Boundaries](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/compositions.md#L71) · [Public Extension Points](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L149)

## Directory

- [Capabilities and Placement](#capabilities-and-placement)
- [Declaring, Installing, and Updating Presets](#declaring-installing-and-updating-presets)
- [Plugin Authoring and Scoping Specifications](#plugin-authoring-and-scoping-specifications)
- [Roles, Prompts, and Context](#roles-prompts-and-context)
- [Skills, MCP, Memory, and Human Commands](#skillmcpmemory-and-human-commands)
- [Tool Authoring, Visibility, and Execution Policy](#tool-authoring-visibility-and-execution-policy)
- [Planning, Long Sessions, and Persistent Goals](#planning-long-sessions-and-persistent-goals)
- [Sub-agents, Teams, and Workflows](#sub-agentteam--workflows)
- [Supplementary Syntax for Official Extension Points](#supplementary-syntax-for-official-extension-points)
- [Session State and Business Persistence](#session-state-and-business-persistence)
- [Web Interface, Business RPC, and Session State](#web-interface-business-rpc-and-session-state)
- [Host Entry and Shared Infrastructure](#host-entry-and-shared-infrastructure)
- [Combination example of evaluation and training presets](#combination-example-of-evaluation-and-training-presets)
- [Acceptance Steps](#acceptance-steps)
- [Verification by Package and Interface](#verification-by-package-and-interface)
- [All assembly rows for the four built-in presets](#all-assembly-rows-for-the-four-built-in-presets)

## Capabilities and placement locations

| To-Do | Placement | Interface Definition |
|---|---|---|
| Add or override presets, configuration display names, defaults, and sorting | profile/bundle patch | `@deepseek-ai/dsh-agent-preset`, defaults in the registry `default` |
| Personas, prompt fragments, template variables, project instructions, time, and real-time context | Presets | `dsh-persona`, `ctx.systemPrompt`, `dsh-agent-instructions`, `dsh-time-context`, `agent.inject()` |
| Skill files, built-in Skills, dynamic Skill providers | Preset contributions, host registry | `dsh-skill-filesystem`, `dsh-tool-skill`, `ctx.skills.registerProvider()` |
| Native Tool, step visibility, PTC, programmatic batch calls, tool presentation metadata | Preset contributions, host registry | `defineTool()`, `ctx.tools.register()`, `restrict()`, `dsh-tool-executor-ptc` |
| Pre-approval judgment, execution gating, wrapping, result checking, auditing, cancellation | Preset-scoped policy plugins | `tools/pre-execute`, `ctx.tools.guard()`, `tools/execute`, `tools/post-execute`, `tools/result` |
| Hook Agent stages, guide next steps, record events | Preset listeners, host provides loop and persistence | `agent/*`, `agent.followup()`, `agent.steer()`, `session/event` |
| Manual slash commands, plan mode, compaction, goals | Presets attach commands and policies; the host provides shared goals, projections, and metering | `ctx.commands.register()`, `dsh-plan-mode`, `dsh-compaction-basic`, `dsh-command-goal` |
| Delegation, parallel workflows, structured subtasks, teams | Preconfigured model entry points and isolatable engines; defaults are mounted by the Host in the registry, team host services, and provider | `dsh-tool-subagent`, `dsh-workflow-ptc`, `ctx.workflowEngine`, `ctx.agentTeams` |
| Shell, persistent terminal, file read/write/search, todos, Q&A, web search, Office, artifact display | Presets declare visible capabilities, consuming Host providers per plugin declarations | `plugins` and tool catalogs for four built-in presets |
| Background tasks, scheduled delivery | Preset hooks for tools/controllers, Host provides jobs/schedule | `ctx.jobs.start()`, `dsh-tool-jobs`, `dsh-tool-schedule` |
| Preset-specific MCP and resources | Presets attach to clients, profiles handle global management | `dsh-mcp-client`, `ctx.mcpResources` |
| Private business services, resource release, replaceable implementations | Provider and consumer assembled within the same isolation group in the preset | `Service` / `ctx.provide()`, `cordis:group`, `isolate`, `ctx.effect()` |
| Session UI, right panel, main workbench, tool cards, chat nodes, user settings | Web profile registers dual bundles; Client selects interface per session | `dsh.client`, `ctx.slots`, `useProjection('agentPreset')` |
| Model provider/credentials, persistence, permissions, Gateway, external entry, Web Server | Host/profile; specific session selection is in the session control plane | `ctx.llm`, `SessionPersistence`, `ctx.permissionPresets`, `@Remote` |
| Business state, events, and UI projections | Shared projections or business Host services, using Session or business tasks as identity | `sessionProjections`, domain storage, and business Remote. When modifying DSH built-in persistent events, separately maintain `SessionEventMap` and format migrations. |

Reference [Extended Practical Index](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/extension-cookbook.zh.md#L145) · [Web Host and Preset Handover Checklist](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L544)

The `SessionEventMap` in the table is the repository's built-in event extension mechanism. Standalone bundles use projections of existing events or persist domain state via their own business storage and Remote. The persistence section details the specific conditions for both approaches. [External Plugin Persistence Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/practices.md#L17)

## Declare, install, and update presets

### New Preset

Create `examples/training-preset/` under the DSH source root and save the local overlay as `cordis.patch.yml` within it. The top level is a patch array, with a set of Loader entries under `insert`.

```yaml
- insert:
    - id: preset-training-data
      name: '@deepseek-ai/dsh-agent-preset'
      config:
        id: training-data
        name: Training data production
        description: Generate and validate training samples.
        order: 10
        plugins:
          - id: persona
            name: '@deepseek-ai/dsh-persona'
            config:
              prefix: |
                You are a training data production Agent.
                Attach data version, source revision, and quality assurance receipts when reporting artifacts.
```

| Location | Writing Standards |
|---|---|
| Declaration line `id` | Loader address, recommended as `preset-<id>`. Match by this address when overriding the declaration. |
| `config.id` | Preset identity saved in the session, unique within the global registry. Source code validates non-empty; naming follows project conventions of lowercase letters, numbers, and hyphens. Remains stable after release to allow historical session recovery. |
| `config.plugins` | Required array of plugin entries. New presets are assembled according to the manifest and access host shared contributions via the scope chain. To retain session-level capabilities from the official `standard`, copy the full manifest of that declaration before modifying. |
| `config.name`, `description`, `order` | Optional display name, description, and sorting. |
| Sub-entry `name` | Plugin package name, public subpath of the package, or module URL. Local Windows examples use `file:///C:/.../plugin.ts`. |
| Sub-entry `id`, `config` | Provide stable IDs for each row to facilitate localization and auditing. Configuration is written according to the plugin's runtime schema. |
| Sub-entry `disabled` | Boolean, `null`, or Loader's `!!js` condition. |
| Sub-entry `inject` | Adds service dependencies for this line; plugins can also export their own `inject` within the module. |
| Sub-entry `group`, `isolate`, `intercept` | `cordis:group` with `group: true` creates a subtree; `isolate` remaps instances by service name; `intercept` is Cordis's local service interception configuration, with specific values defined by service conventions. |

`!!js` is available for values in `disabled` and plugin `config`. On Windows, module URLs can be generated using `[System.Uri]::new((Resolve-Path -LiteralPath $modulePath).Path).AbsoluteUri`. Overlay relocation of relative module names traverses inserted rows and explicit Loader groups; `config.plugins` in presets have a separate mount tree, so use package names or absolute URLs to resolve locations explicitly. Skill directory paths are passed separately as filesystem paths. [Declaration and validation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/README.zh.md#L27) · [Entry format](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/composition-reference.md#L5) · [Overlay path implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/boot/app-boot/src/index.ts#L550)

### Coverage, defaults, and profile

When overriding existing definitions, locate by the outer `id` and provide the **complete config** containing `id`, `plugins`, and required display fields. Top-level `insert` appends new rows; `insert` with a target `id` applies only to Loader groups explicitly marked `group: true`. Preset declarations in the current source have independent mount trees; when overriding `preset-standard`, submit a new manifest with the complete `config.plugins`. Standard configuration layers are applied in the order: bundle, profile patch, home patch, and command-line overlay. [Actual patch algorithm](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/vendor/include/src/patch.ts#L43) · [Preset override method](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/compositions.md#L50) · [Loading order](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/develop/basic/publish.zh.md#L123)

The Web has mounted `agent-preset-registry`. It can be set as the default for new tasks in the Web's Agent preset settings. The deployment layer can also override the following line, but the user's saved `selectedDefault` has higher priority. The accompanying SDK, headless, and ACP use their own compositions. To use presets with these entry points, first identify the Registry and Host dependencies of the used plugins in the target profile, and confirm that the session creation path for that entry point binds the preset. The `preset-training-data` in the Web overlay is registered in the Web's registry. [Web Registry](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L622) · [Registry Default Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/README.zh.md#L35) · [Profile Differences](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L15)

```yaml
- id: agent-preset-registry
  name: '@deepseek-ai/dsh-agent-preset-registry'
  config:
    default: training-data
```

### Local execution and distribution as a bundle

The source startup commands are as follows, to be executed first in the DSH worktree root. Point `$patch` to the actual written overlay. Use `--dump-config` to inspect the merged result for configuration changes, and check runtime logs and the Web preset list to verify plugin activation. [Source execution instructions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/README.zh.md#L33) · [CLI arguments](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/apps/cli/src/args.ts#L165)

```powershell
pnpm install --frozen-lockfile
pnpm run build
$patch = (Resolve-Path -LiteralPath 'examples/training-preset/cordis.patch.yml').Path
pnpm dsh web --dump-config --patch "$patch"
pnpm dsh web --patch "$patch"
```

For production distribution, the installation package provides code and resources; a minimal configuration-based bundle may consist only of the `package.json` below and the `cordis.patch.yml` above. If you have custom plugins, add `exports`, `files`, and dependencies as needed, and change plugin lines to installed package names or exported subpaths. Avoid embedding machine-specific paths in distribution configurations. Declare dependencies that share registries or scope markers with the host as peers, providing matching devDependencies in the development environment. Supported versions can be expressed via `engines.dsh`; the example uses a verified exact pre-release version. [Bundle Writing and Installation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/develop/basic/publish.zh.md#L12) · [Source Package Constraints](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-package.zh.md#L7)

Code in this manual is provided as independent modules or annotated snippets based on capability. When merging into a business package, declare direct dependencies according to each module's `import` statements, including `zod`, `@deepseek-ai/dsh-storage-domain`, and `@deepseek-ai/dsh-working-directory`. `examples/training-preset/` facilitates testing simple overlays, while complete business modules are recommended for inclusion in your own workspace or bundle package. [Source package structure and dependency declarations](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-package.zh.md#L7)

```json
{
  "name": "@local/training-preset",
  "version": "0.1.0",
  "private": true,
  "type": "module",
  "engines": { "dsh": "0.2.2-rc.3" },
  "files": ["cordis.patch.yml"],
  "dsh": { "bundle": { "patch": "./cordis.patch.yml" } }
}
```

Initialized Web profile is available `dsh plugin --profile web add <bundlepath or package name>` installation. Source environments use `pnpm dsh plugin --profile web add <bundlepath or package name>`. local iteration can continue using `--patch`. When plugin dependencies are missing, first check the preset’s loading diagnostics to confirm why the plugin is pending or failed. [Installation methods](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/develop/basic/publish.zh.md#L74) · [Audit mechanism](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/index.ts#L143)

## Plugin writing and scoping specifications

### Entry points and lifecycle of standard plugins

Below is a Host plugin that can run in a source code workspace with the corresponding dependencies. The runtime schema and the same-named TypeScript interface define the configuration, `inject` defines required services, and `apply` handles registration. `ctx.effect()` binds resource cleanup. Timers are created and released with the active version of the preset plugin; business runtime state should be allocated per session or business task.

```ts
import type { Context } from '@deepseek-ai/cordis'
import Schema from '@deepseek-ai/schemastery'

export const name = 'example-heartbeat'
export const inject = ['logger']

export interface Config {
  label: string
  intervalMs: number
}

export const Config: Schema<Config> = Schema.object({
  label: Schema.string().required(),
  intervalMs: Schema.number().min(1000).default(60000),
})

export function apply(ctx: Context, config: Config) {
  const logger = ctx.logger(name)
  ctx.effect(() => {
    const timer = setInterval(() => {
      logger.info('%s', config.label)
    }, config.intervalMs)
    timer.unref()
    return () => clearInterval(timer)
  }, 'example-heartbeat.timer')
}
```

For Cordis APIs such as tool registration and event listening, cleanup responsibility is typically held by the `ctx` at call time. External connections, timers, processes, and subscriptions must be explicitly attached to the effect, terminating started work upon release. Use `ctx.get()` to probe for optional services. If related APIs disappear, consumer plugins declaring hard dependencies will unload and recover along with their dependencies. [Plugin Entry](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cordis-tutorial/01-first-plugin.zh.md) · [Effect](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cordis-tutorial/02-lifecycle-and-effects.zh.md) · [Configuration Schema](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cordis-tutorial/05-config.zh.md#L12)

### Preset scope, single Agent scope, service isolation.

| Mechanism | Applicable Scenarios | Lifecycle Rules |
|---|---|---|
| Registered from preset plugin `ctx` | Contributes tools, prompts, commands, and scopeable event handlers to sessions selecting this preset | The same active version of the preset tree can be shared by multiple Agents |
| Registered from `agent.ctx` | Adds a temporary contribution for a specific Agent only | Released with that Agent's scope |
| Use Session ID/business run ID for payload parameters | Prevent multiple sessions from sharing mutable business state | Persist per-session derived state via Session logs or projections; long-running jobs are held by business storage |
| `isolate` service realm | Replace or privatize Cordis service instances | Providers and consumers resolve instances via the same realm; outside the group, use the original Host lookup path |

Built-in Tools, prompts, and Skills use a scope-aware registry. Custom registries can reuse `ScopedLayers`, `NamedEntries`, `AnonymousEntries`, and `scopeTarget()`. Whether existing SDK or framework services support scoping depends on their actual registration and event routing mechanisms. Plugin code executes within the Host process, inheriting process, file, and network permissions from the deployment layer's actual permissions and business service access controls. [Scope API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/scope/README.zh.md#L24) · [Service Leak Audit and Generations](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/README.zh.md#L54)

Below are the custom service `provider.ts` and consumer `consumer.ts`. Place these plugins under a single group. To read services owned by presets from outside the group, call `ctx.agentPresets.serviceFor(agent, name)`. Pass an Agent or an object with `ctx`. Standard `agent.ctx` service lookup still follows the Host realm.

```ts
// provider.ts
import { Service, type Context } from '@deepseek-ai/cordis'

declare module '@deepseek-ai/cordis' {
  interface Context {
    datasetPolicy: DatasetPolicy
  }
}

export default class DatasetPolicy extends Service {
  constructor(ctx: Context) {
    super(ctx, 'datasetPolicy')
  }

  canSubmit(purpose: string, validated: boolean): boolean {
    return purpose === 'training' && validated
  }
}
```

```ts
// consumer.ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from './provider.ts'

export const name = 'dataset-policy-consumer'
export const inject = ['datasetPolicy', 'logger']

export function apply(ctx: Context) {
  const policy = ctx.datasetPolicy
  ctx.logger(name).debug('Training policy loaded: %s', policy.canSubmit('train', true))
}
```

```yaml
- id: dataset-policy
  name: cordis:group
  group: true
  isolate:
    datasetPolicy: true
  config:
    - id: provider
      name: 'file:///C:/path/to/deepseek-harness/examples/training-preset/provider.ts'
    - id: consumer
      name: 'file:///C:/path/to/deepseek-harness/examples/training-preset/consumer.ts'
```

The two modules only demonstrate service definition and resolution. To enforce training gates, register a guard in the consumer with the shared toolchain and connect it to `canSubmit()`. The batch state required by the guard is provided by trusted task records. [Cordis Service Tutorial](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cordis-tutorial/03-services.zh.md) · [Native Preset Isolation Example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/standard.patch.yml#L72) · [Reading Implementation for Preset Private Services](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/mount.ts#L87)

When registering single-session features to `agent.ctx` in `agent/created`, have the Agent lifecycle hold the registration while the registering plugin retains the corresponding disposer. This ensures contributions added to the Agent are revoked when the plugin is uninstalled. Use the persistent `turn/end` event to read completed turns, the transient `agent/assistant-stream` for real-time text, and `whenIdle()` only when waiting for the entire Agent-driven idle state. [External Plugin Lifecycle Specification](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/practices.md#L11) · [Runtime Event Entry Points](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L69)

### When sessions apply presets

- The registry pre-mounts and audits plugins during definition declaration, then binds created Agents to the corresponding scope. Presets can be switched within the same open empty session; the session locks the selection after the first turn begins. [Registry implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/index.ts#L93) · [Lock check](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/index.ts#L355)
- Running Agents and their corresponding in-process sub-Agents retain their original preset versions. After stopping the Host, sessions restore the current version of the preset by recorded ID; missing IDs prevent restoration. To reproduce experiments, save the bundle version, DSH version, and configuration version separately in the business receipt. [Generations, Sub-Agents, and Recovery](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/README.zh.md#L54)
- When creating a session via Web or API, `agentPreset` can be explicitly passed. Session model selection, reasoning intensity, and permission presets have their respective APIs. Model providers and adapters are configured by the Host. [Session creation parameters](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/session-controller/src/types.ts#L268) · [Model entry point](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/session-controller/src/index.ts#L307) · [Permission presets](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/interaction/permission-presets/README.zh.md#L62)

## Roles, prompts, and context

### Preset personas and system prompts

Add `dsh-persona` to `config.plugins`. `prefix` required,`suffix` defaults to empty string. Both support `{{variable names}}`. `{{provider}}` and `{{model}}` provided by the Agent. The default assembly method is retained below to facilitate simultaneous use of tool guides, plan prompts, and other registered sections. [Persona fields and behavior](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/persona/README.zh.md#L26-L53)

```yaml
- id: persona
  name: '@deepseek-ai/dsh-persona'
  config:
    prefix: |
      You are a training data production Agent; the current model is {{model}}.
      Cite data version, source revision, and actual QC receipts when reporting.
    suffix: |
      Provide a locatable artifact ID after artifact submission.
    complete: false
    includeRuntimeContext: true
```

- `complete: true` makes `prefix` the sole system section. Only one valid `complete` section is allowed per assembly. When enabled, review previously dependent system prompt guidance individually; tool schemas are still assembled by the executor.
- `includeRuntimeContext: false` suppresses optional `PromptContext`, but operational facts marked `required: true` are retained. File instructions, Skill content, and user-role context written directly by plugins each have their own entry points.
- `dsh-persona` is placed within the preset. The persona for the entire deployment is configured via the Host's `dsh-system-prompt`.

[Persona Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/persona/src/index.ts#L24-L71) · [Prompt Scoping Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/system-prompt/README.zh.md#L54-L89)

### Write your own prompts to contribute plugins

`section()` registers stable rules, `variable()` provides values for templates, and `context()` provides session-varying facts. Add the following module as a single line to `config.plugins`. This example uses `workingDirectory.get(agent.session)` to read the **session's current directory**. If `run_id` or data versions are needed, use the same `context()` to read the domain services described later. [Context Assembly and Registration Signatures](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/system-prompt.zh.md#L9-L24) · [Dynamic Context and Cordis API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/system-prompt.zh.md#L76-L179)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-agent'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-working-directory'

export const name = 'training-context'
export const inject = ['systemPrompt', 'workingDirectory']

export function apply(ctx: Context): void {
  ctx.systemPrompt.variable('training_pipeline', () => 'Training Data Production')

  ctx.systemPrompt.section({
    name: 'training:protocol',
    order: 450,
    text: 'This session is responsible for {{training_pipeline}}. Provide a validation receipt when submitting artifacts.',
  })

  ctx.systemPrompt.context({
    name: 'training:workspace',
    order: 300,
    interpolate: false,
    text: ({ agent }) => agent === undefined
      ? ''
      : `Task working directory is ${JSON.stringify(ctx.workingDirectory.get(agent.session))}. `,
  })
}
```

This example demonstrates how to read session state. The standard Host already provides the current directory context; in real projects, this can be replaced with business facts such as dataset versions. The text function of `context()` performs a **synchronous read** and can be called during both assembly and admission refresh phases. External query results are updated in advance by their respective services, while the text function only reads snapshots. Session logs record the current value after snapshot changes or when removed due to compression. [Prompt Provider Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/system-prompt/README.zh.md#L54-L89) · [Working Directory Service](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/working-directory/README.zh.md#L26-L46)

| Interface | Code Standards |
|---|---|
| `section({ name, order, text, interpolate?, complete? })` | Name must be unique within the same scope; order must be a finite number. Same order sorts by name. Preset sections with the same name can override host sections. |
| `variable(name, context => value)` | Names must match `[a-z][a-z0-9_]*`. Variables referenced in templates must have values. Working directories use context services. |
| `context({ name, order, text, interpolate?, required? })` | Skip empty text. Set `interpolate: false` for external content. Use `required: true` only for facts that must be provided with the request. |
| `suppressRuntimeContext()` | Suppresses optional dynamic context within this scope. Each suppressor has its own disposer. |
| `ctx.on('system-prompt/assemble', listener)` | The final presentation stage can process sections, context, and variables. Allow downstream assembly first, preserving other fields in the returned object. Tool declarations are controlled by the schema provider. |
| `tools(context => ({ schemas, knownNames }))` | Low-level tool schema provider for implementations of independent transports or executors. After standard Tool registration, existing executors publish schemas. |

[Assembly Events and Interface Definitions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/system-prompt.zh.md#L120-L242)

For example, placing the following listener in `apply(ctx)` with `systemPrompt` injection allows observing the assembly result. Use `section()`, `context()`, or `agent.inject()` to add prompt content. The underlying waterfall can transform presentation, but delivery plugins should prioritize these independent contribution interfaces per official conventions. [Plugin Practices](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/practices.md#L11-L19)

```ts
ctx.on('system-prompt/assemble', async (_input, context, next) => {
  const result = await next()
  if (context.modelSelection !== undefined) {
    ctx.logger.debug(`Assembled ${result.sections.length} prompt sections.`)
  }
  return result
})
```

### Workspace instructions, time, and other built-in context

Place workspace conventions in the workspace's own `AGENTS.md` so instruction plugins can discover them. Both lines below can be added to presets. `maxBytes` applies separately to user and project instruction chains. Initial loading and subsequent rediscovery are based on the active session working directory and tool events. [Workspace instruction configuration and refresh](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/agent-instructions/README.zh.md#L26-L68) · [Time context configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/time-context/README.zh.md#L24-L49)

```yaml
- id: agent-instructions
  name: '@deepseek-ai/dsh-agent-instructions'
  config:
    maxBytes: 65536
    instructionFileCandidates: [AGENTS.md, CLAUDE.md]
    localInstructionFileCandidates: [AGENTS.local.md, CLAUDE.local.md]
- id: time-context
  name: '@deepseek-ai/dsh-time-context'
  config:
    timeZone: Asia/Shanghai
    refreshIntervalMs: 600000
```

| Built-in Capabilities | Integration Methods and Code Standards |
|---|---|
| tmux location | Add preset line `name: '@deepseek-ai/dsh-tmux-context'` and optionally set `config.refreshIntervalMs: 60000`. Location and layout are recorded only if the process is actually within a tmux pane. [tmux Context](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/tmux-context/README.zh.md#L26-L52) |
| Session Directory | Inject `workingDirectory`, read via `ctx.workingDirectory.get(agent.session)`, modify via `await ctx.workingDirectory.set(agent, path, signal)`, and validate the current path via `ensure(agent, signal)`. The Host manages services, filesystem validation, and persistent records. [Working Directory Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/working-directory/src/index.ts#L135-L182) |
| `@` File Completion | Web Host has `dsh-file-reference-local` installed. Call `ctx.fileReferences.list(agent, query, signal)` to obtain path candidates. Candidate paths should align with the current Agent's `read` namespace; reading files requires actual tool calls. [File Reference Interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/file-reference/README.zh.md#L26-L44) |
| Reference another session | Web Host’s `dsh-session-reference` Supports `@[tag](dsh-session:<encoded-id>)`. Plugin uses `formatSessionReferenceMention({ sessionId, label })` to generate references.`maxReferences`, `maxReferenceBytes`, `referenceContextFraction` Controls bounded snapshots. [Session Reference Protocol](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/session-reference/README.zh.md#L26-L58) |
| DSH checkout / GUI address | The Web Host has mounted `dsh-harness-dev-context`, retrieving addresses from shared services like `webApp` and injecting them into dynamic context. To disable globally, set `disabled: true` for `id: harness-dev-context` in the profile patch. [Context Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/harness-dev-context/README.zh.md#L26-L32) |

### Append context to current step or queue next step

System sections are suitable for stable rules, while `PromptContext` is suitable for the latest state. To insert a user-role message of your own into **an accepted step**, use `agent/pre-step` within this scope. The example adds a snapshot at the first step of each round, preserving the admission decisions of other listeners. [Event Shape and Admission Order](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent/src/runtime-types.ts#L338-L351) · [Listener for Built-in Time Context](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/context/time-context/src/index.ts#L199-L243)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-agent'
import { createUserMessage } from '@deepseek-ai/dsh-llm'

declare module '@deepseek-ai/dsh-llm' {
  interface MessageSourceMap {
    'training-turn-context': {
      kind: 'training-turn-context'
      form: 'snapshot'
      sections: readonly { name: string; text: string }[]
    }
  }
}

export const name = 'training-turn-context'
export const inject = ['agents']

export function apply(ctx: Context): void {
  ctx.on('agent/pre-step', async ({ agent, step, signal }, next) => {
    const decision = await next()
    if (decision.kind !== 'enter' || signal.aborted || step !== 1) return decision

    const text = `Current session ID is ${JSON.stringify(agent.session.id)}. `
    const message = createUserMessage({
      content: [{ type: 'text', text }],
      source: {
        kind: 'training-turn-context',
        form: 'snapshot',
        sections: [{ name: 'training:session', text }],
      },
    })
    return { ...decision, messages: [...decision.messages, message] }
  }, { prepend: true })
}
```

`agent.inject(message)` queues a message for the next acceptance step from external producers; **injection itself does not wake the Agent**. `agent.steer(message)` appends input for the next step and wakes the Agent, while `agent.followup(message)` queues a message to start the next turn and wakes the Agent. All three accept messages created by `createUserMessage()`. `MessageSourceMap` declares independent stable `kind` values for sources, snapshots record `sections`, and single notifications can use `form: 'notice'` and `summary`. If triggers may retry, business updates should ensure idempotency using event IDs, and long-running queries should accept a `signal`. [Agent Inbox](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent/README.zh.md#L56-L82) · [Source Declaration and Message Builder](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/llm/llm/src/message.ts#L45-L135)

## Skills, MCP, memory, and human commands

### Three sources of Skills

Web Host Provides `ctx.skills`. Add `dsh-tool-skill` placed in presets to generate an in-session available directory, allowing the model to `skill({ name })` load the body. Users can also use `/skill name` to explicitly load Skills callable by users. Skill candidates from Host, presets, and Agents are merged, with closer layers taking precedence,`rank` only determining the winner within the same layer. [Skill Scope and Directory](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/skills.zh.md#L9-L16) · [Skill Configuration for Web Profile](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L549-L562)

**Disk or packaged files.** Place `dataset-check/SKILL.md` under `customSkillDirs`. `dataset-check.md` in the root directory is also supported; discovery scans only direct children of the root. Front matter must include at least `name` and `description`. `disable-model-invocation: true` leaves only user or trusted code entry points, while `user-invocable: false` removes the user entry point; these are independent. `includeDefaultRoots: false` narrows the scan scope for this provider only. [File format and scan configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/skill/skill-filesystem/README.zh.md#L30-L76)

```yaml
- id: dataset-skill-files
  name: '@deepseek-ai/dsh-skill-filesystem'
  config:
    providerName: dataset-files
    includeDefaultRoots: false
    customSkillDirs: ['C:/path/to/deepseek-harness/examples/training-preset/skills']
- id: tool-skill
  name: '@deepseek-ai/dsh-tool-skill'
```

```markdown
---
name: dataset-check
description: Check training data coverage based on the provided artifact manifest.
---

First read the current task artifact manifest, then invoke quality assurance tools according to the acceptance protocol.
Reply citing inspected artifacts, actual receipts, and missing items.
```

**Built-in code.** Calling `register()` within `apply(ctx)` of a preset plugin declaring `inject = ['skills']` allows Skills to exist entirely in memory. Use `resourceBase` to specify how relative resources are located. If `invocation` is unspecified, both sides can invoke it. [Runtime Skill Definition](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/skill/skill/src/index.ts#L94-L103) · [Registration Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/skill/skill/src/index.ts#L437-L462)

```ts
ctx.skills.register({
  name: 'dataset-review',
  description: 'Verify collection receipts, data versions, and source revisions.',
  source: 'runtime',
  invocation: { modelInvocable: true, userInvocable: true },
  content: 'Verify collection receipts and artifact IDs item by item, then report the version and provenance of available data.',
})
```

**Remote, database, or other providers.** Register synchronously using `registerProvider()`, placing asynchronous I/O in `list()` and `get()`. `list({ cwd, signal })` submits directory candidates, and `get(candidate, { signal })` loads the full content of the winning item. The following is a complete registration module for a virtual source; replace the static object with remote reads. If the remote source is only partially successful, return `{ candidates, complete: false }`. Call the factory parameter `control.invalidate()` upon version changes, and use `control.signal` to reclaim subscriptions. [Provider Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/skills.zh.md#L17-L62) · [Candidate and Resource Address Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/skills.zh.md#L91-L185)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type { SkillSummary } from '@deepseek-ai/dsh-skill'

export const name = 'dataset-skill-provider'
export const inject = ['skills']

export function apply(ctx: Context): void {
  const skill: SkillSummary = {
    name: 'dataset-acceptance',
    description: 'Apply acceptance rules for training artifacts.',
    source: 'custom',
    provider: 'dataset-catalog',
    invocation: { modelInvocable: true, userInvocable: true },
  }

  ctx.skills.registerProvider(() => ({
    name: skill.provider,
    async list({ signal }) {
      signal?.throwIfAborted()
      return [{ ...skill, rank: 300, locator: skill.name }]
    },
    async get(candidate, { signal }) {
      signal?.throwIfAborted()
      if (candidate.locator !== skill.name) return undefined
      return { ...skill, content: 'Verify source bindings, sample counts, artifact IDs, and complete receipts.' }
    },
  }))
}
```

### MCP connections and resources

Adding `@deepseek-ai/dsh-mcp-client` to the preset plugin manifest enables preset-specific integrations. External server tools are named `mcp__<serverName>__<tool>`. Server instructions are injected as literal text into the system prompt, while resources are read via `list_mcp_resources`, `list_mcp_resource_templates`, and `read_mcp_resource` based on the current Agent's visible servers. `dsh-mcp-resources` can be installed uniformly on the Host. The `dsh-mcp-manager` in Web settings manages the global list. [MCP Configuration and Templates](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-client/README.zh.md#L29-L117) · [Resource Discovery and Reading](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-resources/README.zh.md#L24-L60) · [Global Manager Boundaries](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-manager/README.zh.md#L26-L32)

```yaml
- id: dataset-mcp
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: dataset
    transport: streamable-http
    url: 'http://127.0.0.1:3000/mcp'
    expandTemplates: true
    headers:
      Authorization: 'Bearer ${credential:DATASET_MCP_TOKEN}'
    startupTimeoutMs: 10000
    toolCallTimeoutMs: 60000
```

For local processes, `config` uses `serverName`, `transport: stdio`, `command`, and `args`, with optional `cwd` and explicit `env`. If authentication is required, let the host credential service resolve templates. `serverName` must be unique within the registration layer and match `[A-Za-z0-9_-]{1,32}`. On connection failure, choose background reconnection or `failOnStartupError: true` as needed; during verification, wait for `mcp__...` tool discovery to complete. This DSH MCP connection supports stdio and Streamable HTTP. If the simulator itself provides gRPC, it can be invoked via a gRPC client from a self-registered Tool or a standalone MCP service. [Connection lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-client/README.zh.md#L54-L110)

Existing local resource implementations can directly register via `ctx.mcpResources.register(serverName, provider)`, eliminating the need for a separate MCP connection for read-only resources. Providers adhere to MCP list, template, and read result shapes, and handle cancellation for each call. Below is a virtual text resource provided for the constructed `dataset://acceptance/protocol`. [Resource Registration Interface and Ownership](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-resources/src/index.ts#L19-L100) · [Resource Registration in Built-in Client](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/mcp/mcp-client/src/server-context.ts#L28-L39)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-mcp-resources'
import type { JsonValue } from '@deepseek-ai/dsh-util-values'

export const name = 'dataset-resources'
export const inject = ['mcpResources']

export function apply(ctx: Context): void {
  const resource = {
    uri: 'dataset://acceptance/protocol',
    name: 'Training Data Acceptance Protocol',
    mimeType: 'text/plain',
  }

  ctx.mcpResources.register('dataset-local', {
    async request(request, execution): Promise<JsonValue> {
      execution.signal.throwIfAborted()
      switch (request.method) {
        case 'resources/list':
          return { resources: request.cursor === undefined ? [resource] : [] }
        case 'resources/templates/list':
          return { resourceTemplates: [] }
        case 'resources/read':
          if (request.uri !== resource.uri) throw new Error('The acceptance protocol URI does not exist.')
          return { contents: [{ uri: resource.uri, mimeType: resource.mimeType, text: 'Retain source references and artifact acceptance receipts.' }] }
      }
    },
  })
}
```

### Cross-Session Memory

The current release combination does not include a long-term memory server by default. Official reference overlays exist for Memorix, MCP Reference Memory, and Engram; the `dsh-mcp-client` line from these can be moved into the preset's `config.plugins`. Independent memory systems handle indexing, permissions, and storage, while DSH provides connection, discovery, and invocation. Another implementation involves injecting your own memory or retrieval service into the preset's Tool, returning bounded results, providing a synchronous snapshot via `ctx.systemPrompt.context()`, or retrieving and attaching sources during request admission using `agent/pre-step`. Manual citation of another session, memory retrieval, and automatic context provision are three distinct entry points, each authorized according to their respective data scopes. [Official Long-Term Memory Integration Example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/guide/mcp-memory.zh.md#L1-L36) · [MCP Reference Memory Overlay](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/apps/cli/config/examples/mcp-memory/mcp-reference-memory.cordis.yml)

### New slash commands for user operations

Commands are registered using `ctx.commands.register()` and are discovered and executed within the current Agent's scope. The `/task-status` command below directly returns UI-readable status, allowing users to execute it without triggering model inference. For real status queries, parse `rawInput` according to business syntax and use the `signal` received by the `handler` to call business APIs. [Command Registration and Invocation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/interaction/commands/README.zh.md#L25-L65) · [Handlers and Return Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/interaction/commands/src/index.ts#L40-L79)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-commands'
import type {} from '@deepseek-ai/dsh-working-directory'

export const name = 'task-commands'
export const inject = ['commands', 'workingDirectory']

export function apply(ctx: Context): void {
  ctx.commands.register({
    name: 'task-status',
    description: 'View current session and working directory.',
    handler({ agent, rawInput, signal }) {
      if (rawInput.trim() !== '') {
        return { kind: 'error', text: 'Usage: /task-status.' }
      }
      signal.throwIfAborted()
      const cwd = ctx.workingDirectory.get(agent.session)
      return { kind: 'success', text: `Session ${agent.session.id}\nWorking directory ${cwd}` }
    },
  })
}
```

`name` Fill with lowercase names without `/` . Duplicate names within the same layer are rejected during registration. Commands optionally `input: { hint: '<run-id>', attachments: true }` enable parameter hints and attachment capabilities.`handler` Responsible for consuming `attachments`, validating `rawInput`, and returning `{ kind: 'error', text }` or `{ kind: 'success', text }`. `command/run` and `command/done` paired records according to syntax. Raw parameters are written to logs by the default `recordInput: true` ; can be set to `false`. Skill when an authoritative record already exists. `/skill name` is handed to the Skill loading mechanism, commands execute business logic via `ctx.commands`, and operations such as account settings remain authorized by the Host. [Command Lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/commands.zh.md) · [User Invocation of Skills](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/skill/tool-skill/README.zh.md#L52-L57)

## Tool authoring, visibility, and execution policies

Entries in the following YAML snippets belong under the preset's `config.plugins`; snippets marked as Host belong at the top level of the Web profile patch. Tool registration, executor selection, and event listeners can be contributed by presets to the Host registry; registration is revoked with the plugin's Cordis lifecycle. [Toolkit Reference](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/README.zh.md#L49) · [Plugin Locations for Host and Presets](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/compositions.md#L71)

### Write a business Tool usable for both Native and PTC.

A Tool plugin can register multiple definitions. Below is a complete example that can be added directly to a custom tool module. It validates the incoming collection manifest, returns structured counts, and supports Web card replay via optional display metadata.

```ts
import type { Context } from '@deepseek-ai/cordis'
import { defineTool, ToolArgsError } from '@deepseek-ai/dsh-tools'

export const name = 'artifact-tools'
export const inject = ['tools']

export function apply(ctx: Context) {
  const countArtifacts = defineTool({
    name: 'count_artifacts',
    description: 'Count files in the specified collection manifest, retaining each input entry.',
    parameters: {
      items: {
        type: 'array',
        items: { type: 'string' },
        required: true,
        description: 'Artifact name relative to the collection package.',
      },
    },
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        properties: {
          count: { type: 'integer', required: true },
        },
      },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
      presentationMeta: (_args, value) => ({ count: value.count }),
    },
    async execute({ items }, exec) {
      exec.signal.throwIfAborted()
      if (items.some(item => item.trim() === '')) {
        throw new ToolArgsError(['items must contain only non-empty names'])
      }
      return { count: items.length }
    },
    isConcurrencySafe: () => true,
  })
  ctx.tools.register(countArtifacts)
}
```

| Interface | Writing Conventions |
|---|---|
| `name`, `description`, `parameters` | Names must be unique within the same scope; choose stable business prefixes. Closer scopes can shadow definitions with the same name. `run_code` is reserved by the framework. The parameter root is a field table, with `required: true` defined on the field definition. Explicit object nodes declare `additionalProperties`. Cross-field constraints that cannot be expressed by the input schema are handled by `ToolArgsError(string[])`. |
| `output.schema`, `execute(args, exec)` | Business return values conform to the schema, which can be objects, arrays, scalars, or `null`. Return standard lossless JSON data, omitting undefined fields and keeping numbers finite. For time-consuming I/O, pass `exec.signal` downstream until work started by this call is cleaned up before settling. Expected execution failures use `HarnessError` subclasses with stable `code`s. Domain results are expressed by the tool's own schema. |
| `output.render`, `output.presentationMeta` | `render` projects visible content blocks from the value model. `presentationMeta` writes limited structured facts to the tool result log. `presentCall` and `presentResult` are optional Host presentation projections; replay requires these callbacks to be free of I/O, time, or random number dependencies. Web-specific cards are registered on the Client via `tool.call.toolview` and read raw events and `result.meta`. |
| `isConcurrencySafe`, `timeoutMs` | Only calls that are parallel-safe return `true`; omission implies exclusive execution. `timeoutMs` is a positive millisecond budget, enforced only after the Host or applicable scope mounts `dsh-tool-call-timeout-policy`. `maxParallelToolCalls` belongs to the Agent loop; programmatic concurrency for PTC is configured separately. |
| `exec.deferContext()`, `exec.concludeTurn()` | The former queues a `UserMessage` with a registered source, delivered after tool results. The latter marks the end of the current turn upon successful results, suitable for explicit protocol endpoints. Notifications originating outside the current Tool can use `agent.inject()`, delivered in the next permitted request. |

When directly registering a raw JSON Schema `ToolDefinition`, validate inputs manually. `defineTool` uses the repository's schema DSL to infer TypeScript types and validate parameters, while the output specification is snapshotted, validated, and frozen by the shared pipeline. To enable Tools to call simulation or training services, retain this interface, connect `execute` to the business Client, write large artifacts to business storage, and return structured IDs, status, and locatable artifact references. [Tool Writing Reference](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-tool.zh.md) · [Tool Definition and Execution Context](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/contracts.ts#L245) · [Lossless Output Validation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/pipeline.ts#L557)

### Restrict Tool Availability

- Static composition controls preset contributions by adding or removing provider entries. If tools originate from the Host or upper scopes, preset plugins can call `ctx.tools.restrict({ deny: ['working_directory'] })`. This requires the name to exist in the inherited tools of the calling scope. The `allow` list also only includes known inherited tool names and intersects with other restrictions. For definitions at this layer, use line-level assembly or conditional control during registration. [Scope Registration and Restriction Source](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/index.ts#L128) · [Global and Scoped Tool Tests](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/tests/scoped.spec.ts#L125)
- Step-level availability is controlled via `register(definition, { when })`. The function receives `agent`, `modelSelection`, and `signal`. Returning `false` excludes the tool from both declaration and dispatch for that step. Throwing an error causes step preparation to fail. Retries and internal PTC calls within a step reuse the admitted set. Conditions should read only necessary state, may be asynchronous, and must support cancellation. The example uses business state functions available at registration time. [Conditional Tool Protocol](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/contracts.ts#L105) · [Admission Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/index.ts#L239)

```ts
ctx.tools.register(countArtifacts, {
  when: ({ agent, signal }) => {
    signal.throwIfAborted()
    return hasActiveCaptureRun(agent.id)
  },
})
```

### Write permission gating, dispatch wrapping, and log monitoring

The example below is a standalone preset plugin. It applies to presets with a `start_training` tool. The validation rules in the example are for demonstration; formal data packages and permission checks should use your business services.

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-tools'

export const name = 'training-policy'
export const inject = ['tools']

export function apply(ctx: Context) {
  ctx.on('tools/pre-execute', async (exec, next) => {
    if (exec.name !== 'start_training') return next()
    const decision = await next()
    if (decision.kind !== 'allow') return decision
    return {
      kind: 'ask',
      reason: 'Submit a dataset for training',
      displayReason: { en: 'Start the training run?', zh: 'Submit this training run?' },
    }
  })

  ctx.tools.guard(exec => {
    if (exec.name !== 'start_training') return undefined
    const args = exec.arguments
    if (typeof args === 'object' && args !== null
      && 'manifestId' in args && typeof args.manifestId === 'string'
      && args.manifestId.trim().length > 0) {
      return undefined
    }
    return {
      reason: 'Submitting training requires a manifestId.',
      info: { name: 'TrainingAdmissionError', code: 'MANIFEST_REQUIRED' },
    }
  })

  ctx.on('tools/result', (exec, result) => {
    if (exec.name === 'start_training') {
      ctx.logger.info(JSON.stringify({
        tool: exec.name,
        callId: exec.callId,
        sessionId: exec.agent?.id,
        status: result.isError ? 'failed' : 'completed',
      }))
    }
    return undefined
  })
}
```

| Execution Phase | Interfaces and Conventions |
|---|---|
| Before invocation | `ctx.on('tools/pre-execute', async (exec, next) => …)`. `return next()` passes to the next layer. Can return `{ kind: 'deny', reason }`, `{ kind: 'ask', reason }`, or `{ kind: 'cancel' }`. `ask` uses Host approval. `exec.arguments` here are frozen. |
| Final Gate | `ctx.tools.guard(exec => reasonOrUndefined)`. Synchronous, occurring after pre-policy and approval but before tool execution. Rejection reasons cannot be overridden by subsequent policies. Checks requiring external information should be placed in asynchronous pre-policies or business services, with final verification performed by the service that actually modifies the training state. |
| Dispatch wrapping | `ctx.on('tools/execute', async (exec, next) => …)`. Typically use `try { return await next() } finally { … }` to record duration. Timeout wrappers can temporarily replace `exec.signal`, restoring it in `finally` and waiting for downstream stabilization. Before retrying actions with side effects, confirm results based on business idempotency keys and service receipts. |
| Result inspection | `ctx.on('tools/post-execute', async (exec, result, next) => …)`. Can `return next()`, or return `{ kind: 'block', feedback: [{ type: 'text', text: reason }] }`. Upon acceptance, `content` or `value` can be replaced and `additionalContexts` attached. Replacing canonical values triggers re-validation. Business side effects that have already occurred are rolled back or compensated by the business service itself. |
| Post-hoc observation | `tools/result` reads frozen results, with callbacks returning `undefined`. It can collect `callId`, `rootCallId`, operation name, session, and status. `tools/change` is a registration change notification; events themselves are not filtered by presets. `tools/ptc-dispatch-log` can process log content from programmatic sub-calls. |

The Host's default configuration mounts tool timeouts, result spilling, and session persistence checkpoints. `spill-policy.config.maxInlineTokens` affects inline display, using the spill storage provided by the Host. When only rewriting display content, PTC can still access the original specification values. To control fields readable by the program, handle them by value in business output or result policies. Pre-call tool gating applies to DSH distribution; spatial production systems should still validate training partitions and available artifacts at each service entry point. [Event and Return Value Definitions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/events.ts#L6) · [Pre- and Post-Decision Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/contracts.ts#L365) · [Host Wrapper Layer](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/base/cordis.patch.yml#L418) · [Result Processing](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/pipeline.ts#L505)

### Select Native, PTC, or standalone program tools

Choose one to include in the preset. The Web host already has Native defaults; if omitted, they are inherited by scope. Each scope contains only one executor. [Executor Assembly](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/README.zh.md#L75)

```yaml
- id: native-executor
  name: '@deepseek-ai/dsh-tool-executor-native'
```

```yaml
- id: ptc-executor
  name: '@deepseek-ai/dsh-tool-executor-ptc'
  config:
    maxParallelSubCalls: 4
    maxSubCallsPerMinute: 120
```

Native directly exposes the schema of visible tools. PTC exposes `run_code` and the TypeScript SDK. Within the program, use `await tools.count_artifacts({ items: ['rgb.png', 'depth.exr'] })` to obtain `{ count: 2 }`, and use `inspect(...)` to select content displayed to the model. Internal calls still undergo parameter validation, approval, guards, logging, and result processing. PTC requires the host's `ptcRuntime`, tool and prompt services, and the working directory at invocation time. The current Web base composition provides the Node PTC runtime. Concurrency applies only to sub-calls marked as parallel-safe; the actual total call count is calculated based on the runtime timeout and `maxSubCallsPerMinute`. [PTC Configuration and Invocation Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tool-executor-ptc/README.zh.md#L26) · [Base Runtime](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/base/cordis.patch.yml#L407) · [Official PTC Preset](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/ptc.patch.yml#L127)

Existing configurations may use `@deepseek-ai/dsh-agent-tool-presentation`, where `config.mode` is required and accepts `native` or `ptc`. This is a still-available compatibility entry point, though the source is marked as deprecated. New presets attach executors directly; both entry points use the same scoped executor location. When the compatibility entry point selects PTC, it retains the inherited executor until the runtime is first acquired. Attaching PTC directly waits for required injection, and preset availability checks can identify this dependency. [Compatibility Entry Source](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent-tool-presentation/src/index.ts#L19) · [Compatibility Entry Loading Sequence](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent-tool-presentation/README.zh.md#L40)

Custom executors use `ctx.tools.setExecutor(executor)`, implementing `ToolExecutor.describe(definitions)` and `execute(batch)`. Reusing `ToolExecutionPipeline` and `executeToolBatch` from `@deepseek-ai/dsh-tools/pipeline` allows sharing strategies and logging. Results are delivered in the order of input calls, with one settlement result per call. Respect `batch.signal`, wait for started work to finish, and submit tool logs and subsequent context according to the contract. The native executor serves as the shortest implementation example. [Executor Interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/executor.ts#L60) · [Native Executor Source](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tool-executor-native/src/index.ts#L1)

To run programs with private capabilities using only one tool, named program tools can be registered in the Native preset. `privateDefinitions` are complete `ToolDefinition[]` provided by code, requiring no global registration with the model. Dependency declarations include `tools`, `ptcRuntime`, and the `workingDirectory` required by the runtime. [Factory Code and Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tool-executor-ptc/src/run-code.ts#L13)

```ts
import { createRunCodeTool } from '@deepseek-ai/dsh-tool-executor-ptc/run-code'

ctx.tools.register(createRunCodeTool(ctx, {
  name: 'batch_quality_check',
  description: 'Batch validate scenarios using approved quality control operations.',
  runtime: ctx.ptcRuntime,
  tools: privateDefinitions,
  limits: { maxParallelSubCalls: 4, maxSubCallsPerMinute: 120 },
}))
```

### Use built-in tools and a persistent shell

When mounting built-in Tools directly, fill in fields according to the corresponding package's `Config`. Tools in Web such as terminal, file system, language services, retrieval, and background tasks depend on their respective Host services. This table shows the package name suffixes and common configurations required for mounting lines; all full package names start with `@deepseek-ai/dsh-`, and plugin subpaths are filled in as per the table. Each model parameter and complete default configuration can be found in the generated directory. [Tool names and service dependencies overview](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/tool-catalog.zh.md#L16) · [Configuration fields for each package](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/config-catalog.zh.md)

| Capability | `name` Suffix | Authoring Specification |
|---|---|---|
| File I/O, image reading | `tool-fs` | `config: { applyPatch: false }` omits `apply_patch`. To mount only specific operations, use the four boolean fields: `read`, `readImage`, `write`, `edit`. Refer to the built-in `minimal` profile. |
| File and text search | `tool-fs-search` | `config: { sampleOverCapGlobResults: false }`. Use according to the parameter schema for `glob` and `grep`. |
| Single shell | `tool-bash`, `tool-pwsh` | Select PowerShell on Windows and Bash on other platforms, coordinating with the Host shell/sandbox backend. Can be disabled for `standard` using `disabled: !!js process.platform === 'win32'` and inverse conditions. |
| Persistent shell and interactive PTY | `tool-bash-persistent`, `tool-pwsh-persistent`, `tool-terminal` | Persistent shells maintain the directory, variables, and functions for the same Agent. PTY tools provide explicit open, read/write, signal, and close operations. Both depend on `terminals`. For the same name `bash` or `pwsh` within a scope, only one implementation is selected. |
| User Q&A | `tool-ask-user` | Use Host `userQuestions`; write `config: { mode: timed }` if timed mode is required. Defaults to blocking for a reply; timed mode supports foreground timeout. |
| Session todos | `tool-todo` | `config.allowParallelInProgress` is required. `todo_write` writes session events; each Agent's own todos are read via their respective session projections. |
| Search and fetch web pages | `tool-web` | `config: { fetch: true, searchTimeoutMs: 60000 }` is the configuration adopted by `standard`. Host `web` registers the actual provider. |
| Documents, Spreadsheets, Slides | `tool-office`, `tool-present` | Attach the selected package, using its Office conversion, rendering, recalculation, or artifact presentation tools. Verify dependencies and configuration per package in the directory. |
| Working Directory, LSP, Session Query | `tool-working-directory`, `tool-lsp`, `tool-session-query` | Depends on existing working directory, LSP, or session query services. LSP also requires a provider. Session query tools are read-only and include caller authorization. |
| Plugin management, plugin marketplace, and Cordis checks | `plugin-manager/tools`, `plugin-market/tools`, `tool-cordis` | Loaded via Host services with explicit dependencies. The check tool is one use case of the built-in `cordis` preset. Similar tools are selected based on actual model capabilities and profile. |
| Workflows, Scheduled Tasks, Background Control, Teams | `tool-workflow`, `tool-schedule`, `tool-jobs`, `tool-agent-team` | The scope of workflows and tasks is defined below. Scheduled task definitions and scheduling services are maintained by the Host; model entry points can be mounted according to presets. |

Persistent PowerShell can reuse the `minimal` isolation group. The following example installs only the Windows branch; a full cross-platform example would also configure Bash backends and tools for non-Windows environments. Providers and consumers within the group resolve the same `terminals` realm. [Official persistent shell grouping](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/minimal.patch.yml#L34) · [Persistent PowerShell configuration definition](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/shell/tool-pwsh-persistent/src/index.ts#L455)

```yaml
- id: persistent-shell
  name: cordis:group
  group: true
  isolate:
    terminals: true
  config:
    - id: pty
      name: '@deepseek-ai/dsh-terminal'
    - id: terminal-pwsh
      name: '@deepseek-ai/dsh-terminal-bash'
      disabled: !!js process.platform !== 'win32'
      config:
        shellDialect: pwsh
        timeoutMs: 300000
    - id: persistent-pwsh
      name: '@deepseek-ai/dsh-tool-pwsh-persistent'
      disabled: !!js process.platform !== 'win32'
      config:
        timeoutMs: 300000
        maxOutputChars: 16000
```

### Background tasks and queryable run progress

When the preset includes `dsh-tool-jobs` and the Host provides `dsh-jobs-local`, long-running jobs can be published within the tool to obtain a `jobId`, which users and Agents control via `job_list`, `job_output`, and `job_kill`. By default, the Web interface delegates controller entries to each preset. The `owner` field records the Session ID of the calling Agent; `run(handle)` synchronously returns `cancel` and `done`, with `done` resolving after cleanup. For remote training on the business side, a persistent `runId` can be maintained and returned alongside the current process's `jobId`. [Job Producer Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/jobs/jobs/src/types.ts#L139) · [Job Runtime](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/jobs/jobs/README.zh.md#L39) · [Web Assembly](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L540)

```yaml
- id: tool-jobs
  name: '@deepseek-ai/dsh-tool-jobs'
  config:
    maxWaitTimeoutMs: 600000
    completionDelivery: quiet
```

Below are the producer functions callable by the tool module. This module requires injection of `tools` and `jobs` and must declare a type dependency on `@deepseek-ai/dsh-jobs` for its package. `prepare` is implemented by the project; upon receiving a cancellation signal, it must stop its own I/O or cancel tasks via the business protocol.

```ts
import type { Context } from '@deepseek-ai/cordis'
import type { JobOutcome } from '@deepseek-ai/dsh-jobs'
import { ToolContextUnavailableError, type ToolRunContext } from '@deepseek-ai/dsh-tools'

declare module '@deepseek-ai/dsh-jobs' {
  interface JobKindMap {
    'prepare-manifest': 'prepare-manifest'
  }
}

export function startPreparation(
  ctx: Context,
  exec: ToolRunContext,
  manifestId: string,
  prepare: (manifestId: string, signal: AbortSignal) => Promise<string>,
) {
  exec.signal.throwIfAborted()
  if (exec.agent === undefined) {
    throw new ToolContextUnavailableError('Preparing a manifest requires a calling Agent')
  }
  const jobId = ctx.jobs.start({
    kind: 'prepare-manifest',
    label: 'Prepare ' + manifestId,
    owner: exec.agent.id,
    toolCall: { callId: exec.callId, rootCallId: exec.rootCallId },
    run(job) {
      const controller = new AbortController()
      const done = Promise.resolve().then(async (): Promise<JobOutcome> => {
        try {
          job.updateProgress('Preparing manifest')
          const result = await prepare(manifestId, controller.signal)
          if (controller.signal.aborted) return { status: 'killed' }
          return { status: 'completed', result }
        } catch (error) {
          if (controller.signal.aborted) return { status: 'killed' }
          return { status: 'failed', detail: String(error) }
        }
      })
      return { cancel: reason => controller.abort(reason), done }
    },
  })
  return { kind: 'background' as const, jobId }
}
```

After successful publication, the Job's own signal controls the lifecycle. Canceling the current tool wait and stopping background production are two distinct operations. For foreground waits, drive operations directly within the Tool using `exec.signal`. References for production commitments, read cursors, and observation interfaces are `JobSpec` and existing Bash background production code. [Ownership and cancellation conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-tool.zh.md#L58) · [Bash producer instance](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/shell/tool-bash/src/index.ts#L306)

### Acceptance Tools and policies

Use the same side-effect-free test operation to validate public schemas, input validation, canonical results, execution policies, and scopes. Native sessions can enter real dispatch in host tests using the following call. `agent` comes from the active session created by the test, and `signal` belongs to this call. The `arguments` in the call block are raw JSON strings. Log coordinates are omitted here; the formal Agent loop writes to real step logs. Tests for conditional tools must generate a `toolSet` applicable to that step and release it after batch settlement. [Batch API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/executor.ts#L20) · [Scope Tests](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/tests/scoped.spec.ts#L125)

```ts
import { randomUUID } from 'node:crypto'
import { ToolCallId } from '@deepseek-ai/dsh-llm'

const batch = await ctx.tools.execute({
  agent,
  signal,
  calls: [{
    type: 'tool-call',
    id: ToolCallId(randomUUID()),
    name: 'count_artifacts',
    arguments: JSON.stringify({ items: ['rgb.png', 'depth.exr'] }),
  }],
})
```

Expect `batch.results[0]?.result` to succeed with `value` as `{ count: 2 }`. The corresponding PTC session sends `run_code`, using `inspect(await tools.count_artifacts({ items: ['rgb.png', 'depth.exr'] }))` as `code`, accompanied by a brief `description`. Test invalid inputs, pre-cancellation, guard rejections, and invisibility in other presets. For tools involving writes, verify in the test backend that the business interface call count is zero when rejection occurs. [PTC invocation and output](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tool-executor-ptc/README.zh.md#L105)

## Planning, long sessions, and persistent goals

### Plan mode and user review

Convert `dsh-plan-mode` Mounted in presets as an isolated group.`section` The only required configuration. Users can input `/plan`, `/plan <message>` or `/plan off`. The model submits a plan via `exit_plan_mode({ plan })` starting with a level-one Markdown heading such as `# heading`. The review requires an interactive Host `userQuestions`. Plan status is written to the session and is recoverable. Prompts provide planning guidance, while actual executable actions are controlled by tool policies, sandboxing, and approvals. [Plan Mode Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/plan/plan-mode/README.zh.md#L26) · [Official Plan Assembly](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/standard.patch.yml#L51)

```yaml
- id: planning
  name: cordis:group
  group: true
  isolate:
    planMode: true
  config:
    - id: plan-mode
      name: '@deepseek-ai/dsh-plan-mode'
      config:
        section: |
          First record data source, revision, collection parameters, and acceptance criteria.
          Use exit_plan_mode to submit the complete production plan for user review.
```

Plugins within the same realm can inject `planMode` and call `ctx.planMode.get(agent)` and `ctx.planMode.set(agent, active)`. `set` may return `queued` during an open turn, committing only at the next approved step. [Plan Controller API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/plan.zh.md#L51)

### Context compression and tool result pruning

Attach the backend, optional pruner, and `/compact` command to the same preset according to official grouping. The Host retains shared token metering, LLM, and Session services. `dsh-compaction-basic` supports automatic window pressure and confirmed overflow recovery. When configuring a separate policy for smaller windows, populate `provider` and `model` from the actual routing, set a positive summary output limit, and ensure the retention budget is below the trigger threshold. Choose either `retainRatio` or `retainTokens`, and pair `summarizationProvider` with `summarizationModel`. Assign independent persistent records to observable training specs and artifact references, allowing retrieval by ID after compaction. [Official Compaction Grouping](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/standard.patch.yml#L72) · [Window and Retention Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/compaction/compaction-basic/README.zh.md#L49)

```yaml
- id: compaction
  name: cordis:group
  group: true
  isolate:
    compaction: true
    toolResultPruner: true
  config:
    - id: compaction-basic
      name: '@deepseek-ai/dsh-compaction-basic'
      config:
        thresholdRatio: 0.8
        retainRatio: 0.16
        headroomTokens: 8192
        maxTokens: 4096
    - id: command-compact
      name: '@deepseek-ai/dsh-command-compact'
    - id: tool-result-pruner
      name: '@deepseek-ai/dsh-compaction-tool-result-pruner'
      config:
        thresholdChars: 8192
        headChars: 4096
        tailChars: 1024
```

`auto: false` preserves on-demand compaction. Custom backends implement `CompactionEngine`, providing at least `compactIfNeeded`, `compactNow`, and range compaction per the abstract interface, while maintaining correct call/result pairing and checkpoints. Consumers resolve `ctx.compaction` within the same realm. Pruning occurs only after compaction is triggered, with original results retained in the session log. The base Host also uses `dsh-compaction-image-offload` to handle model-specific image budget errors and retries. [Compaction Backend Interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/compaction/compaction/src/index.ts#L110) · [Tool Result Pruning](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/compaction/compaction-tool-result-pruner/README.zh.md#L44) · [Image Omission Recovery](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/compaction/compaction-image-offload/README.zh.md#L28)

### Persistent goals and auto-continuation within the same session

The Web host already has `dsh-goal` and `dsh-goal-round-driver`. Presets only mount user-facing commands and model-facing tools. The driver decides whether to schedule the next round based on the goal's state, enabled continuations, idle status, and round quotas. After resuming a session, users can authorize continuations with `/goal resume`. [Web Goal Ownership](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L564) · [Driver Behavior](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/goal/goal-round-driver/README.zh.md#L26)

```yaml
- id: command-goal
  name: '@deepseek-ai/dsh-command-goal'
- id: tool-goal
  name: '@deepseek-ai/dsh-tool-goal'
  config:
    blockedAfterConsecutiveRounds: 3
```

`/goal <objective>` creates and enables a continuation; `/goal pause`, `/goal resume`, `/goal edit <objective>`, and `/goal clear` manage the lifecycle. The model reads the current version using `get_goal()`, creates goals with `create_goal({ objective, max_goal_rounds })`, and updates them by version using `update_goal({ goal_id, revision, action })`. The `blocked` status requires `blocked_reason`; reporting blocks during autonomous rounds is also constrained by the configured consecutive round threshold. Training applications can call `ctx.goals.create(agent, { objective, maxGoalRounds: 8 })` within trusted Host code. Pass the Agent's current `{ id, revision }` when updating. Model-side creation and modification enforce checks for direct human input and root Agent permissions. Goals persist session objectives and round progress, while external training queue job states are managed by the training backend. [Command Syntax](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/goal/command-goal/README.zh.md#L27) · [Goal Tool Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/goal/tool-goal/README.zh.md#L28) · [Goal Service API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/goal.zh.md#L176)

## Sub-agents, Teams, and Workflows

### Initiates a sub-agent and selects a preset for it

The Web Host has registered `subagents`, `spawn`, and `fork`. Presets select tool entry points. The following demonstrates pinning the default sub-agent to `dataset-qc`; this ID must be declared in another preset. `allowedAgentPresets` is a whitelist allowing the model to select via `agent_preset`, including the default ID. If only `agentPreset` is configured, the selection is fixed. In-process spawn supports independent presets, while fork inherits the parent preset and history from completed turns. When an explicit child preset is omitted, local sub-agents join the parent agent's current preset generation. [Web Delegation Attribution](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/cordis.patch.yml#L593) · [Child Presets and Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/subagent/tool-subagent/README.zh.md#L42)

```yaml
- id: dataset-qc-child
  name: '@deepseek-ai/dsh-tool-subagent'
  config:
    provider: spawn
    toolName: check_dataset_quality
    agentPreset: dataset-qc
    allowedAgentPresets: [dataset-qc]
    maxDepth: 1

- id: subagent-fork
  name: '@deepseek-ai/dsh-tool-subagent'
  config:
    provider: fork
    toolName: subagent_fork

- id: subagent-controls
  name: '@deepseek-ai/dsh-tool-subagent-control'
  config:
    interrupt: true
```

- `maxDepth` specifies the recursion depth, defaulting to the Host value if omitted. `modelSelection: true` and `modelDiscovery: true` allow adding instances that support these capabilities. The latter adds `list_subagent_models`, enabled once per scope. `agentOptions` can configure `provider`, `model`, `reasoningEffort`, and `maxTokens` for child agents on supported backends; explicit model selection remains subject to routing and session policy checks. Alternative providers such as ACP, Codex, Claude Code, and DSH SDK are mounted by the Host and declare their supported capabilities.
- Standard delegation tools return activation handle information; completion results are delivered via background notifications. The control plugin adds `send_message`, `list_agents`, `wait_agent`, and optionally `interrupt_agent`. When the model requires verifiable JSON from sub-agents, use `ctx.subagents.startActivation()` via host code, provide `outputSchema`, read `result.structured`, and check `stopReason` before consuming the result.
- The program must manage cleanup for published activations. `signal` initiates unpublishing; after publishing, it must conclude with `dispose()` and await the exact activation. `delivery: 'caller'` means the caller consumes the result, while `'parent'` delegates notification to the parent Agent. [Subagent Features and Lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/subagent/subagent/README.zh.md#L49) · [Control Tools](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/subagent/tool-subagent-control/README.zh.md#L33) · [Activation Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/subagent/subagent/src/types.ts#L28)

The following structure is available in plugins injecting `subagents`. `parent` is the active Agent of the current call, and `signal` comes from the caller.

```ts
const child = await ctx.subagents.startActivation({
  provider: 'spawn',
  agentPreset: 'dataset-qc',
  label: 'Check capture manifest',
  prompt: [{ type: 'text', text: 'Verify the current collection checklist and return the pass status.' }],
  parent,
  signal,
  delivery: 'caller',
  outputSchema: {
    type: 'object',
    additionalProperties: false,
    properties: { passed: { type: 'boolean' } },
    required: ['passed'],
  },
})

let stopping: Promise<void> | undefined
const requestStop = () => {
  stopping ??= child.dispose()
  void stopping.catch(() => {})
}
signal.addEventListener('abort', requestStop, { once: true })
try {
  if (signal.aborted) requestStop()
  const outcome = await child.result
  signal.throwIfAborted()
  if (outcome.stopReason !== 'completed') throw new Error('Collection quality check incomplete')
  return outcome.structured
} finally {
  signal.removeEventListener('abort', requestStop)
  await (stopping ?? child.dispose())
}
```

### Team shared task board and collaboration

The default Web Host includes `dsh-agent-team` and `dsh-tool-agent-team`. Team mode is stored per root Session and is disabled by default. Root Sessions can enable it via the model menu. The programmatic entry point is `await ctx.agentTeams.setEnabled(rootAgent, true, signal)`. Once enabled, subsequent steps in the entire tree expose `team_task_create`, `team_task_get`, `team_task_list`, and `team_task_update`. Standard startup, discovery, and communication still use `subagent`, `list_agents`, and `send_message`. Shared tasks support dependencies, version-comparison updates, and assignment; task changes do not wake idle members, so messages must be sent when delivering new work. Write scopes serve to notify collaborators. [Team Mode and Host Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/team/agent-team/README.zh.md#L26) · [Team Tool Registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/team/tool-agent-team/src/index.ts#L94)

To enable all new root Sessions by default during deployment, apply the following **Host patch**. To enable it only for specific presets, have the trusted entry point call `setEnabled` on the created root Agent after selecting the preset. The Team service and already mounted tools are provided by the Host. [Root session mode API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/agent-team.zh.md#L78) · [Official defaultEnabled patch](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/apps/cli/config/examples/team-mode.yml)

```yaml
- id: agent-team
  config:
    defaultEnabled: true
    maxTasks: 256
```

In the trusted plugin injecting `agentTeams`, the following example claims the task using the current version. The service rejects expired versions, allowing re-reading to decide whether to retry. Dependency completion and ownership rules for the same task are checked by the Team service. [Team API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/team/agent-team/src/index.ts#L103) · [Shared task update types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/team/agent-team/src/types.ts#L143)

```ts
const task = await ctx.agentTeams.createTask(rootAgent, {
  subject: 'QC office-01',
  description: 'Verify alignment of camera frames, annotations, and manifest.',
  writeScopes: ['reports/office-01/'],
}, signal)

await ctx.agentTeams.updateTask(rootAgent, {
  taskId: task.id,
  expectedRevision: task.revision,
  action: 'claim',
}, signal)
```

### Programmable multi-agent orchestration

Place `workflow-ptc` and `tool-workflow` in the same `workflowEngine` isolation group within the preset. The underlying dependencies include the Host's TypeScript PTC runtime, sandbox, and named subagent provider. The engine supports configuration for `provider`, `maxConcurrentAgents`, `maxTotalAgents`, `maxItemsPerCall`, and `syncTimeoutMs`. It handles resource cleanup for scripts and sub-agents, with execution explicitly accepting caller signals. Enabling `enableRunInBackground` for `tool-workflow` also requires the Host Job service and the preset's `tool-jobs` controller. [Workflow Engine Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/workflow-ptc/README.zh.md#L26) · [Workflow Tools and Background Mode](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/tool-workflow/README.zh.md#L26)

```yaml
- id: dataset-workflow
  name: cordis:group
  group: true
  isolate:
    workflowEngine: true
  config:
    - id: workflow-engine
      name: '@deepseek-ai/dsh-workflow-ptc'
      config:
        provider: spawn
        maxConcurrentAgents: 4
        maxTotalAgents: 40
        maxItemsPerCall: 128
        syncTimeoutMs: 5000
    - id: workflow-tool
      name: '@deepseek-ai/dsh-tool-workflow'
      config:
        toolName: run_dataset_workflow
        maxResultChars: 12000
        enableRunInBackground: true
```

Tool parameters include `meta`, `script`, an optional JSON object `args`, and `run_in_background` if allowed. Scripts use pure JavaScript, where `agent()`, `parallel()`, `pipeline()`, `phase()`, and `log()` are runtime-provided entry points, supporting top-level `await`. The `agent()` options passed by the model support `label`, `phase`, `provider`, `model`, and an object-root `schema`. If independent presets are required for each subtask, use `startActivation({ agentPreset, ... })` from the previous section to initiate an in-process spawn. Upon normal failure of a sub-Agent, the script receives `null`; protocol errors or budget overruns cause the entire workflow to error. [Script Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/workflow/README.zh.md#L30) · [`agent()` Option Validation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/workflow-ptc/src/runtime.ts#L237)

```js
phase('Quality Inspection Collection')
const checks = await parallel(args.sceneIds.map(sceneId => () =>
  agent('Check the collection artifacts for scene ' + sceneId + ' and return a summary.', { label: sceneId })
))
return {
  results: args.sceneIds.map((sceneId, index) => ({
    sceneId,
    check: checks[index],
  })),
}
```

Within the same isolated group, your business plugin can inject `workflowEngine`, passing validated `args` and script text. Users must always call `dispose()` in a `finally` block. Workflow events such as `workflow/start`, `workflow/phase`, `workflow/log`, `workflow/agent-start`, `workflow/agent-end`, and `workflow/end` can serve as observation sources, while checkpoints and retries for formal training jobs are still recorded by your own job service. [Programmatic Execution and Events](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/workflow/README.zh.md#L49) · [Run Handle Definition](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/workflow/workflow/src/runtime-types.ts#L19)

```ts
const run = ctx.workflowEngine.start({
  script,
  meta: { name: 'capture-qc', description: 'Batch check collection artifacts' },
  args: { sceneIds: ['office-01', 'office-02'] },
  parent,
  signal,
  maxTotalAgents: 2,
})
try {
  const result = await run.result
  if (result.stopReason !== 'completed') {
    throw new Error(result.error ?? result.stopReason)
  }
  return result.value
} finally {
  await run.dispose()
}
```

## Supplementary syntax for official extension points

### Receive Agent lifecycle events

The plugin can select listeners for `agent/created`, `agent/status`, `agent/pre-step`, `agent/request`, `agent/request-error`, `agent/turn-stopping`, and session-routed log events within presets. The following listeners observe Agent creation and status changes. To observe settled turns, subscribe to the persistent `turn/end` event. To capture model text, additionally listen to `agent/assistant-stream`, using committed Assistant events as the final record. [Agent Event Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent/src/runtime-types.ts#L285) · [Session Broadcast and Scoping](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/src/index.ts) · [Event Producers and Consumers](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/event-producer-consumer.zh.md)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-agent'

export const name = 'training-agent-status'
export const inject = ['agents', 'logger']

export function apply(ctx: Context): void {
  const logger = ctx.logger(name)
  ctx.on('agent/created', ({ agent }) => {
    logger.info('Created %s', agent.session.id)
    return undefined
  })
  ctx.on('agent/status', ({ agent, status }) => {
    logger.debug('Session %s has status %s', agent.session.id, status)
  })
}
```

Events have two styles. Observer events only read the payload, while waterfall events return the result of `next()` or a valid decision as declared. Call `followup()` to make an existing Agent start the next round, and `steer()` to guide the model in the next request of the current round. For unattended loops, define termination conditions and explicit business states for tasks, advancing via committed round events. [Extension Points and Agent Input Operations](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/extension-cookbook.zh.md#L151)

### Cordis checks, plugin management, and plugin marketplace

`cordis` creative mode demonstrates that Cordis checks, plugin management, and plugin marketplace Tools can be included in custom presets. The check Tool provides read-only descriptions of runtime APIs and configurations. Actual installation, updates, and access rules for management Tools are handled by the Host. Reusing the declarations below requires corresponding profile services; management items are enabled based on `profileContext`.

```yaml
- id: tool-cordis
  name: '@deepseek-ai/dsh-tool-cordis'
- id: tool-plugin-manager
  name: '@deepseek-ai/dsh-plugin-manager/tools'
  disabled: !!js "!ctx.get('profileContext')"
- id: tool-plugin-market
  name: '@deepseek-ai/dsh-plugin-market/tools'
  disabled: !!js "!ctx.get('profileContext')"
```

[Creative Mode Full Assembly](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/cordis.patch.yml#L124) · [Cordis Inspection Capabilities](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/extensions/tool-cordis/README.zh.md)

## Session state and business persistence

### Derive state from existing Session logs

Preset plugins can register state folding for sessions via `ctx.sessionProjections`. Registry definitions are shared across the Host by `key`, while state units are isolated per Session. If `wire` is omitted, the projection is Host-only. The example below counts calls for a sample tool based on committed `tool/call` events. This represents the **call count**; successful executions require matching corresponding `tool/result` events and checking `message.isError`. The example uses `artifactUsage`, which is for Host inspection only. The Web section provides an alternative `artifactCallCount` with a wire shape; choose one registration per scenario. Select keys that align with business semantics, upgrade `stateVersion` when state shape or folding semantics change, and ensure `apply` returns the original reference for irrelevant events. [Projection API, Lifecycle, and Versioning](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-projection/README.zh.md#L24-L73) · [Tool Event Fields](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/src/types.ts#L364-L391)

```ts
import type { Context } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-session-projection'
import { z } from 'zod'

export const name = 'artifact-usage-projection'
export const inject = ['sessionProjections']

export async function apply(ctx: Context): Promise<void> {
  await ctx.sessionProjections.register({
    key: 'artifactUsage',
    stateSchema: z.object({ calls: z.number().int().nonnegative() }),
    stateVersion: 1,
    init: () => ({ calls: 0 }),
    apply(state, event) {
      if (event.type !== 'tool/call' || event.data.name !== 'count_artifacts') {
        return state
      }
      return { calls: state.calls + 1 }
    },
  })
}
```

- To read state, retain the handle returned by `await register(...)` and call `handle.stateOf(agent.session)`, or use `handle.readerFor(session)` to generate a session-bound read function. Projection registration is released with the plugin fiber; to release early, use `await handle.dispose()`.
- To send to the browser, declare merge `SessionProjectionMap` in `@deepseek-ai/dsh-session-projection/types` and add `wire: { viewSchema, view }`. To omit large fields in list summaries, use `SessionProjectionSummaryExcluded<T>` aligned with `wire.summary: false`. Projections are session read models; fields provided to the frontend should contain only business information allowed for that session.
- Select consumers required for preset mounting, such as commands and contexts. If the workbench reads this projection across sessions, placing the definition uniquely in the Host facilitates maintaining availability for all deployed sessions. Do not capture different preset parameters in folded closures of the same-named projection; same name and version share a single definition.

[Projection Definition Source](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-projection/src/index.ts#L80-L136) · [Client Field Type Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-projection/src/types.ts#L10-L44)

### Persist tasks, receipts, and artifact indices separately

Persist batches, run IDs, training status, scenario acceptance, and checkpoints in a business service, allowing preset plugins to read or update them. This enables browsers, training workers, and Agents to access the same business facts via `run_id`. Within existing DSH hosts, use `defineDomain()` to define schema-backed KV domains. The Web base already provides `storageDomain` and a JSON backend. Below is a minimal service suitable for a Host plugin line, maintaining the current run associated with each session. Full job history can be stored by the training service keyed by `run_id`. Other modules can declare `inject: ['sessionRuns']` to use `get(agent.session.id)`, or integrate it with Remote or dynamic contexts. [Base Storage Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/base/cordis.patch.yml#L176-L190) · [Typed Storage and Persistence Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/storage/storage-domain/README.zh.md#L24-L74)

```ts
import { Service, type Context } from '@deepseek-ai/cordis'
import { defineDomain, domainTable, type Domain } from '@deepseek-ai/dsh-storage-domain'
import { z } from 'zod'

const runSchema = z.object({
  runId: z.string().min(1),
  datasetVersion: z.string().min(1),
})
type RunBinding = z.infer<typeof runSchema>

const runDomain = defineDomain({
  name: 'session_runs',
  version: 1,
  tables: { bindings: domainTable(runSchema) },
})

declare module '@deepseek-ai/cordis' {
  interface Context {
    sessionRuns: SessionRuns
  }
}

export default class SessionRuns extends Service {
  static inject = ['storageDomain']
  private domain!: Domain<typeof runDomain>

  constructor(ctx: Context) {
    super(ctx, 'sessionRuns')
  }

  protected async [Service.init](): Promise<void> {
    const domain = await this.ctx.storageDomain.open(runDomain)
    this.ctx.effect(() => () => domain.close(), 'session-runs.close')
    this.domain = domain
  }

  get(sessionId: string): RunBinding | undefined {
    return this.domain.table('bindings').get(sessionId)
  }

  async bind(sessionId: string, input: RunBinding): Promise<void> {
    await this.domain.table('bindings').put(sessionId, runSchema.parse(input))
  }
}
```

The service is mounted once by the Host; database domains are identified by name, and duplicate opens of an already open domain are rejected. Use a business backend with a concurrency protocol when multiple processes or services write concurrently. TypeScript declaration merging for `SessionEventMap` handles types only; adding required persistent events also requires synchronizing the DSH fork's event vocabulary, reader, format, and migrations. External preset plugins can collapse built-in events or write their persistent state to separate domains. The current `appendPluginRecord()` is reserved for DSH's own experimental packages. To wait for session log disk writes, use `await ctx.sessions.flush(session)` as a persistence barrier. [External Plugin Persistence Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/practices.md#L17-L22) · [Session Writing and Flushing](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/README.zh.md#L70-L91) · [Persistent Format Admission](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/persistence.zh.md#L188-L197)

### Landing point for BenchForge production workflow

This repository divides production workflows according to the above interfaces; new capabilities continue to use these boundaries:

| Location | Responsibility |
| --- | --- |
| `src/dsh/production/projection.mjs` | Replays production state from standard tools, body, turns, and delivery events; exposes session projection to Client. |
| `src/dsh/production/lifecycle.mjs` | Consumes projections, providing bounded progress and delivery reminders at formal `agent/pre-step` and `agent/turn-stopping` interfaces; continues based on persistent receipts after the user window expires. |
| `src/dsh/host/session_operations.mjs` | The Host uniquely registers production projections and production audits for the `storageDomain`; manages audit continuation records and plugin resource release. |
| `src/dsh/tools/scene/capture/` | The Host holds an independent `storageDomain` for capture continuation, automatically tracking accepted jobs and restoring terminal state notifications; repair obligations are retained by session and run identity. Tools only submit and query; Clients only consume projections. |
| `src/pipelines/benchmark/` | Compiles evaluations into explicit S1–S5 dependencies, saving stage receipts and continuation state for original runs. |
| `src/capabilities/scene_library/`, `src/service_access/production_receipts.py` | Confirm scene versions and collection evidence via production service task records; batch-read acceptance receipts. Local handwritten pass files do not establish acceptance. |
| `src/ui/workbench/` | Reads projections, invokes Remote, and displays real state and artifacts; does not hold continuation timers or determine business acceptance. |

Progress reminders require only a public work summary, do not display hidden reasoning, and do not treat tool call counts as completion ratios. Continuation records belong to the session and original plan; user pauses, cancellations, or new pending instructions block automatic continuation. Production lifecycle is not enabled for normal chat. If old plans lack S2 scenario acceptance or S3 annotation validation, return `needs_plan_revision`; if they lack real collection or native trajectories, return `needs_evidence`. Do not declare robot walking complete based on camera animations or endpoint resets. Tool names are centrally provided by `src/capabilities/benchmark_design/resources/tool-names.json` for registration, prompts, and UI references.

S1's review identity is determined by `src/pipelines/benchmark/design/plan_review.py` based on the current session's effective plan, rather than creating new windows for each saved filename. Repeated saves, renaming of one-to-one objects with unchanged role semantics, artifact binding updates, and narrowing the set of objects with existing geometric exceptions preserve the original review ID, deadline, pause status, and user instructions; new files are still saved as independent versions. Goals, quantities, native collection requirements, scoring rules, hard scene requirements, and expanded geometric exceptions remain part of contract comparison, with changes recorded in `review_revision.changed_fields`. Different request files or explicit `new_task=true` initiate independent tasks. Workbench user edits that have already been validated and applied retain their original window; `applies_edit` cannot be forged to inherit approval. Saves, version activations, and review publications are serialized per session, while other sessions can run in parallel. When a model opens a phase window, the review key is taken from the current plan or executor receipt; repeatedly reopening the same review by changing keys is not allowed. Approved states no longer prompt for waiting; execution failures must be reported as execution issues and cannot revert to 'waiting for user confirmation'.

Business persistence uniformly uses connection and transaction entry points in `src/database/`, with domain queries located in `src/storage/`. DSH Host audit timers, workbench operations, and Python tools must use the same service configuration; database credentials are passed only via the host environment, and the Client does not access SQL or connection information. Connection pools belong to the process and cannot be released by single tool calls; plans and audits are locked by workspace and session. Importing historical JSONL ledgers is an explicit write-stop migration, preserving historical audit ID mappings within workspace and session scopes; historical DSH Session event formats remain unchanged. See [Database Boundary Documentation](../src/database/README.md) for configuration, migrations, and real PostgreSQL validation.

Database regression uses an isolated PostgreSQL test database; set `BENCHFORGE_TEST_POSTGRES_URL` and run `python -m unittest discover -s tests -v`. Each test uses an independent schema and cleans up upon completion. The frontend regression entry point is `node --test src/dsh/production/lifecycle.test.mjs src/dsh/workbench/artifacts/artifacts.test.mjs`. Controlled service receipts are used to validate workflows and do not represent acceptance of actual model or simulation capabilities.

## Web interface, business RPC, and session state

For the same Web profile, you can deliver evaluation and training workbenches, session-specific buttons and sidebars, tool cards, real-time status, and replayable records. **Presets select the session's Host capabilities; the Web Client reads the session's preset ID to determine rendering.** The Web module registry scans enabled rows in the main Loader tree. Preset sub-plugins reside in a separate in-memory tree; when constructing `PresetTree`, the original `subtree` and `subgroup` links of the main tree owner are restored. To send a component to the browser, enable its dual-side entry in the main tree of the Web profile. [Preset tree implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/mount.ts#L8-L23) · [Web module scanning](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/modules/src/index.ts#L1118-L1127)

### Declare installable page plugins

Prepare the following four files in the custom bundle root directory. The minimal example displays a 'Training Details' button for the registered `training-data` session and opens the right-side tab for the same session.

```text
task-workbench/
├── package.json
├── cordis.patch.yml
├── index.js
└── client.js
```

The `dsh.client.inject` in `package.json` is a browser module graph dependency, while the `inject` exported by the Client plugin is the Cordis **service name** it requires. Both declare their actual dependencies separately. For source development, use the repository's `clientBundle` to generate `lib/client.js`, following the `tsdown.config.ts` of built-in pages. The following four files use the official template's lazy-CJS format, suitable for initial mount verification. [Browser Package Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/client-modules.zh.md#L92-L100) · [Official Minimal Manifest](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/templates/decoration/package.json#L1-L21) · [Built-in Page Build Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-schedule/tsdown.config.ts)

```json
{
  "name": "@local/task-workbench",
  "version": "1.0.0",
  "private": true,
  "type": "module",
  "exports": {
    ".": "./index.js",
    "./client": "./client.js"
  },
  "files": ["index.js", "client.js", "cordis.patch.yml"],
  "dsh": {
    "bundle": { "patch": "./cordis.patch.yml" },
    "client": {
      "platform": "web",
      "inject": [
        "@deepseek-ai/dsh-client-ui-session",
        "@deepseek-ai/dsh-client-ui-conversation",
        "@deepseek-ai/dsh-client-ui-sidebar-right"
      ]
    }
  }
}
```

`cordis.patch.yml` inserts lines with bare package names into the profile main tree. A bundle can deliver other Host lines as well as declarations from `@deepseek-ai/dsh-agent-preset`. The Client entry point starts/stops with this root line. [Dual Package Mounting Rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-settings-card.zh.md#L56-L68)

```yaml
- insert:
    - id: task-workbench-ui
      name: '@local/task-workbench'
```

The Host entry point in `index.js` provides the Loader lifecycle for page packages.

```js
export function apply() {}
```

`client.js` registers session header buttons and right-side tabs. React reads from the host module table. Session slots include `useProjection`. Buttons do not render until the session projection is loaded. [Browser Template](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/templates/decoration/client.js) · [Standard Props for Session Slots](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-session/src/client/index.ts#L140-L166) · [Right Sidebar Tab API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-sidebar-right/README.zh.md#L83-L97)

```js
window.__ModuleLoader__.load({
  id: '@local/task-workbench',
  factory(require) {
    const { createElement: h } = require('react');
    const presetId = 'training-data';
    const tabKind = 'training-details';
    const tabId = '@local/task-workbench';

    function TrainingButton({ useProjection, open }) {
      const selected = useProjection('agentPreset');
      if (selected !== presetId) return null;
      return h('button', { type: 'button', onClick: open }, 'Training Details');
    }

    function TrainingTab({ sessionId, useProjection }) {
      const selected = useProjection('agentPreset');
      if (selected !== presetId) return null;
      return h('section', null,
        h('h2', null, 'Training Details'),
        h('p', null, 'Session ' + sessionId),
      );
    }

    return {
      inject: ['slots', 'sidebarRight', 'sidebarRightTabs'],
      apply(ctx) {
        ctx.effect(() => ctx.sidebarRightTabs.register({
          id: tabId,
          kind: tabKind,
          title: () => 'Training Details',
        }));
        ctx.slots.inject('sidebar.right.pane.tab', () => ctx.slots.register({
          name: 'sidebar.right.pane.tab',
          key: tabId,
        }, TrainingTab));
        ctx.slots.inject('conversation.session.header.actions', () => ctx.slots.register({
          name: 'conversation.session.header.actions',
          id: 'training-details-open',
          inject: sessionId => ({
            open: () => ctx.sidebarRight.openTabIn(sessionId, tabKind),
          }),
        }, TrainingButton));
      },
    };
  },
});
```

First, create or install the DSH Web profile and prepare build artifacts, then install the local bundle using a relative path. For source branches, replace `dsh` with `pnpm dsh` and execute from the source worktree. Local directories can also be added via the Web plugin management page. Example text is written directly in JS for easy copying; for production, use `ctx.locale.register` and bind localized text via the slot's `locale`. [Install Bundle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/develop/basic/publish.zh.md#L76-L114) · [UI Localization and Lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/ui-plugin.md#L9-L13)

```powershell
dsh plugin --profile web add ./task-workbench
dsh --profile web --dump-config
dsh web
```

### Frontend entry comparison and registration paradigm

| Location | Registration Interface | Applicable Scenarios |
|---|---|---|
| Next to the session title, in the right-end tool area | `conversation.session.header.actions` / `conversation.session.header.utilities` | Adds "Inspect Artifacts", "Training Details", and "Open Receipt" based on presets. [Session Header Slots](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-conversation/src/client/contract/slots.ts#L251-L263) |
| Auxiliary controls within the input box | `conversation.composer.dock` | Select training batches, add dataset references. The session slot provides the session ID. [Input box declaration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-conversation/src/client/apply.ts#L468-L482) |
| Session body view | `conversation.view` | Opens the training state and run details of a session. The view registry generates a shared tag manifest; component bodies can read preset projections. [Tag manifest implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-conversation/src/client/apply.ts#L214-L233) |
| Session Right Tabs and Resource Previews | `ctx.sidebarRightTabs.register`, `sidebar.right.pane.tab`, optional `sidebar.right.pane.tab.title` | Job details, log streams, scene previews. Open by `kind`; body and title are dispatched by defined `id`. [Tab Registration Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-sidebar-right/src/client/tab-registry.ts#L94-L139) |
| Global main workbench | `sidebar.panellist` + `main` | Register the left-side entry and main page with the same ID, displaying the task list and allowing session creation from presets. [Automation management page example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-schedule/src/client/index.ts#L216-L246) |
| Tool display in conversation | `tool.call.toolview` | Renders collection receipts and quality check cards based on real wire tool names. [Tool Card Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-tool/src/client/contract/slots.ts#L16-L31) |
| Independent Business Event Card | `ctx.uiConversation.events.register` + `conversation.chat.node` | Renders business receipts from standard conversation events into replayable cards. [Event Node Writing Example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/conversation.zh.md#L76-L257) |
| Product settings, plugin details | `settings.section`, `settings.general.item`, `settings.plugins.tab`, `plugins.detail.actions/badge/section` | Provide default parameters, summaries, or connection configuration entry points. [Settings slot contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-settings/src/client/contract/slots.ts#L27-L87) · [Plugin detail extensions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-settings-card.zh.md#L44-L55) |
| Input commands, references, shortcuts | `ctx.commandUi`, `ctx.inputTriggers`, `ctx.shortcuts` | Add UI actions, slash parameter selection, `@` dataset references, or shortcut entries. [Command UI](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-commands/src/client/contract.ts#L74-L144) · [Trigger Source Contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-input-trigger/src/types.ts#L149-L214) · [Terminal Shortcut Example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-sidebar-terminal/src/client/index.ts#L55-L69) |
| Global overlays, replacements, and wrappers | `shell.overlay`, and owner-declared `chain`, `hoc`, `single` | Global toasts, selector-matched replacements, and wrapping of existing content. Use owner-declared slots and types. [Overlay definitions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-layout/src/client/index.ts#L97-L107) · [Slot types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-slots/README.zh.md#L26-L48) |

The following is an implementation template for use in Client `apply(ctx)`. TypeScript plugins import slot types from the `/client` entry of the corresponding owning package and derive props using `PropsRuntime<'slot-name'>`. Business callbacks are passed to components via `inject`. Shared entries and services in the table are loaded by the profile; `useProjection('agentPreset')` reads the session preset committed by the Host. Uncommitted selections in blank drafts, session list summaries, and projections of running sessions have distinct lifecycles. The Host locks the session's preset after the user initiates the first turn. [Framework props contract](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-slots/README.zh.md#L36-L48) · [Preset projection folding](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/session.ts#L16-L43) · [Lock check](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/index.ts#L355-L374)

**Main Workbench.** The `id` in `sidebar.panellist` must match the `key` in `main`. The sidebar owner provides selection and navigation; icons render only glyphs. The `WorkspacePickerPage` below is a business component that obtains a `WorkspaceId` from the workspace selector and calls the injected action. The Client injects `slots` and `uiWorkspace`. Evaluation can launch `data-evaluation` using the same workbench. [Built-in sidebar icons](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-schedule/src/client/TaskManagerIcon.tsx#L1-L17) · [Session creation options](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-workspace/src/client/navigation.ts#L28-L91)

```tsx
const panelId = 'task-workbench'

ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
  name: 'sidebar.panellist',
  id: panelId,
  order: 15,
  label: () => 'Evaluation and Training Workbench',
}, WorkbenchIcon))

ctx.slots.inject('main', () => ctx.slots.register({
  name: 'main',
  key: panelId,
  inject: () => ({
    startTraining: (workspaceId: WorkspaceId) =>
      ctx.uiWorkspace.startSession(workspaceId, { agentPreset: 'training-data' }),
    startEvaluation: (workspaceId: WorkspaceId) =>
      ctx.uiWorkspace.startSession(workspaceId, { agentPreset: 'data-evaluation' }),
  }),
}, WorkspacePickerPage))
```

**Session View.** Read the session projection and route the body. Use session header buttons and right-side tabs when entries should appear only in specific presets. To efficiently maintain custom view snapshots from the session log, register a builder using `ctx.uiConversation.views.register({ target, create })`; each session receives an instance from `create` with `empty`, `replace({nodes,timeline})`, and `apply({upserts,timeline})` methods. The built-in Trajectory implements both view slot and target builder. [view slot example](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-trajectory/src/client/index.ts#L75-L101) · [builder interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-conversation/src/client/contract/conversation.ts#L285-L333)

```tsx
function WorkbenchView({ useProjection }: PropsRuntime<'conversation.view'>) {
  const preset = useProjection('agentPreset')
  if (preset === 'training-data') return <TrainingView />
  if (preset === 'data-evaluation') return <EvaluationView />
  return <p>No evaluation or training tasks in the current session.</p>
}

ctx.slots.inject('conversation.view', () => ctx.slots.register({
  name: 'conversation.view',
  id: 'task-workbench',
  order: 20,
  label: () => 'Workbench',
}, WorkbenchView))
```

**Tool Receipt Card.** Produce persistable JSON metadata via `presentationMeta(_args, value)` in the Host Tool's `output`. For example, if the tool result has a `count` field, set `presentationMeta: (_args, value) => ({ artifactCount: value.count })`. The Client identifies `preparing`, `start`, and `result` items individually; legacy records may lack metadata, and failures still display actual output. Cards and tools correspond by wire name, with Native and PTC internal tools using the same keyed mechanism. [Persistent Presentation Metadata](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/src/schema.ts#L484-L503) · [Tool Presentation Lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-tool/README.zh.md#L38-L53)

```tsx
import type { ToolCallViewProps } from '@deepseek-ai/dsh-client-ui-tool/client'

function ArtifactCard(props: ToolCallViewProps) {
  if (props.phase !== 'result') return <p>Counting artifacts</p>

  const { block } = props
  const meta = block.meta
  if (!block.isError && meta && typeof meta === 'object'
    && 'artifactCount' in meta && typeof meta.artifactCount === 'number') {
    return <p>Counted {meta.artifactCount} artifacts</p>
  }

  const text = block.content.flatMap(item => item.type === 'text' ? [item.text] : []).join('\n')
  return <pre>{text || block.error?.reason || 'No output to display'}</pre>
}

ctx.slots.inject('tool.call.toolview', () => ctx.slots.register({
  name: 'tool.call.toolview',
  key: 'count_artifacts',
}, ArtifactCard))
```

**Replayable Business Cards.** Include business receipts in the `meta` field of standard `tool/result` events. For example, the Host's training launch Tool declares `presentationMeta: (_args, value) => ({ kind: 'training-receipt', runId: value.runId })` after successful result validation. The Client renders a side-channel receipt card for completed calls; `match` checks only a single event, and a stable `callId` serves as the card identity. `buildViewNode` returns a stable key and persistent sorting coordinates. For multi-stage scenarios, extend the matcher to pair multiple supported standard events by stable business IDs. When rendering simultaneously in both the Tool card and independent node, each should carry the content required by the business logic. [Standard Tool Events](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/src/types.ts#L363-L395) · [Event Node Lifecycle](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/conversation.zh.md#L252-L268)

```tsx
import type { ConversationNodeDefinition } from '@deepseek-ai/dsh-client-ui-conversation/client'
import type { ChatNodeViewProps } from '@deepseek-ai/dsh-client-ui-chat/client'

interface TrainingCardData {
  readonly runId: string
}

declare module '@deepseek-ai/dsh-client-ui-chat/client' {
  interface ChatNodeDataMap {
    'training-run': TrainingCardData
  }
}

function trainingReceipt(meta: unknown): TrainingCardData | null {
  if (meta === null || typeof meta !== 'object'
    || !('kind' in meta) || meta.kind !== 'training-receipt'
    || !('runId' in meta) || typeof meta.runId !== 'string') return null
  return { runId: meta.runId }
}

const definition: ConversationNodeDefinition<TrainingCardData> = {
  kind: 'training-run',
  target: 'chat',
  match: event => {
    if (event.type !== 'tool/result' || event.data.message.isError
      || !trainingReceipt(event.data.meta)) return null
    return { id: String(event.data.message.source.callId), role: 'start' }
  },
  start: (_context, match) => {
    const receipt = match.event.type === 'tool/result'
      ? trainingReceipt(match.event.data.meta)
      : null
    if (!receipt) throw new Error('training-run requires a training receipt')
    return receipt
  },
  update: context => context.state,
  buildViewNode: context => {
    if (!context.state || !context.start) return null
    return {
      key: context.key,
      kind: 'training-run',
      id: context.id,
      target: 'chat',
      anchorSeq: context.start.event.seq,
      location: context.start.location,
      visibility: 'visible',
      data: context.state,
    }
  },
}

function TrainingCard({ node }: ChatNodeViewProps<'training-run'>) {
  return <p>Training job {node.data.runId} submitted</p>
}

ctx.uiConversation.events.register(definition)
ctx.slots.inject('conversation.chat.node', () => ctx.slots.register({
  name: 'conversation.chat.node',
  key: 'training-run',
}, TrainingCard))
```

Ordinary plugin session records use persistent events registered in DSH. Merging `SessionEventMap` via TypeScript alone leaves new events unreadable by legacy and published builds. If you maintain your own DSH fork and require new events, you must also maintain the generated event catalog, persistence schema, compatibility migrations, and recovery tests. `appendPluginRecord()` is reserved for experimental packages within the DSH repository. [Plugin Event Compatibility Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/practices.md#L15-L22) · [Experimental Record Boundaries](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/README.zh.md#L72-L80)

**Settings and editing controls.** On pages owned by the business logic under `settings.section`, append a row to `settings.general.item`. For immediate persistence, model Host Config as `Volatile<T>`, e.g., `endpoint: z.string().volatile()`. Read the actual value using `.get()` at the start of the next operation. Editable configurations use the Config Editor, with forms managed by schema and revision. Use credential references or `role('secret')` for secret fields. [Configuration Forms and Persistence](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-settings-card.zh.md#L7-L44) · [Real Settings Page Registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-settings-models/src/client/index.ts#L132-L145)

```tsx
ctx.slots.inject('settings.section', () => ctx.slots.register({
  name: 'settings.section',
  id: 'task-workbench',
  order: 30,
  label: () => 'Workbench Settings',
  inject: () => ({ loadSettings, saveSettings }),
}, WorkbenchSettings))
```

**User commands and input references.** Register executable preset commands on the Host using `ctx.commands.register`. On the Client, use `ctx.commandUi.decorate` to add selection popups to existing Host commands, or `ctx.commandUi.register` to register commands that run exclusively in the browser. The Client surface's `available` function receives session identity and uses `ctx.sessions.binding(sessionId)` to retrieve the loaded projection. Register reference sources with `ctx.inputTriggers.registerSource`, respecting the AbortSignal for candidate loading; `onPick` returns inserted text or structured references. [Host command registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/interaction/commands/README.zh.md#L30-L56) · [Client command contributions and decorations](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-commands/src/client/contract.ts#L85-L144) · [Trigger source interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-input-trigger/src/client/contract.ts#L11-L25)

```ts
import type { ClientSessionContext } from '@deepseek-ai/dsh-client-ui-input-trigger/client'

const trainingAvailable = ({ sessionId }: ClientSessionContext) =>
  ctx.sessions.binding(sessionId)?.session.projections.faceOf('agentPreset').getSnapshot()
    === 'training-data'

ctx.effect(() => ctx.commandUi.register({
  name: 'training-panel',
  label: () => 'Training Panel',
  available: trainingAvailable,
  ui: {
    kind: 'action',
    run: ({ sessionId }) => ctx.sidebarRight.openTabIn(sessionId, 'training-details'),
  },
}))

ctx.effect(() => ctx.inputTriggers.registerSource({
  trigger: '@',
  name: 'Training Dataset',
  async candidates(session, { query, signal }) {
    if (!trainingAvailable(session)) return []
    const matches = await listDatasets({ query, signal })
    return matches.map(item => ({ name: item.id, label: item.title }))
  },
  onPick: ({ candidate }) => ({ text: candidate.name }),
}))
```

This code relies on the corresponding Web components being assembled by the profile. When adding new slots, the owner first declares the slot's kind and scope, and external plugins contribute within the corresponding namespace. Owners requiring conditional replacement can declare `chain`, where registered items use `select` to return matching data or `null`. For multi-layer wrapping, use `hoc` and pass through `children`. `single` and `keyed` prevent duplicate registrations. Shortcut registration follows the permission and focus determination of `ctx.shortcuts.register({ id, label, regions, modals, resolve, defaults })`, where `resolve` returns `blocked` if no session exists. [Slot Registration Discipline and Chain](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-slots/README.zh.md#L46-L70) · [Real Shortcut Registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-sidebar-terminal/src/client/index.ts#L55-L69)

### UI state, RPC, and resource previews

| State Ownership | Authoring Method |
|---|---|
| Which tab/form draft the current user has expanded | Client local state or slot store. Isolate by business ID or session ID across tabs/sessions. |
| Existing tool calls, receipts, and progress summaries in Session logs | `ctx.sessionProjections` derives projections from standard events; Client reads them using `useProjection`. |
| Cross-session run numbers, queues, artifact versions, and metric history | Persisted by the Host business service or database. The workbench queries via Gateway Remote, locating data with explicit business identity. |
| Large files, camera images, generation logs, or high-frequency metrics | The Host holds resources; the Client reads them via controlled URLs, resource providers, or streaming Remote. Queues, run numbers, and replayable summaries are retained in business records. |

**Session Projection.** Place types in Client-safe type exports. For example, define `artifactCallCount` to count how many times the model requests artifact inventory in the current session based on standard `tool/call` events. It counts call requests; success counts must be calculated separately based on settlement events and tool identity. Update `stateVersion` when state structure or replay semantics change. Hosts read synchronously using retained handles, while Clients use `useProjection('artifactCallCount')`. [Projection Definition and Registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-projection/README.zh.md#L33-L73) · [Standard Tool Events](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/session/src/types.ts#L363-L395)

```ts
// shared/projection-types.ts, imported as types by both Host and Client
declare module '@deepseek-ai/dsh-session-projection/types' {
  interface SessionProjectionMap {
    artifactCallCount: number
  }
}
export {}
```

```ts
// Host Domain Package
import { z } from 'zod'
import type { Context } from '@deepseek-ai/cordis'
import type { ProjectionDefinition } from '@deepseek-ai/dsh-session-projection'
import type {} from './shared/projection-types.js'

export const inject = ['sessionProjections']
const countSchema = z.number().int().nonnegative()

const artifactCalls = {
  key: 'artifactCallCount',
  stateVersion: 1,
  stateSchema: countSchema,
  init: () => 0,
  apply: (count, event) => event.type === 'tool/call' && event.data.name === 'count_artifacts'
    ? count + 1
    : count,
  wire: { viewSchema: countSchema, view: value => value },
} satisfies ProjectionDefinition<'artifactCallCount', number>

export async function apply(ctx: Context): Promise<void> {
  await ctx.sessionProjections.register(artifactCalls)
}
```

Projected folds remain synchronous, returning the original reference when ignoring irrelevant events. To read from the Host, save the handle returned by registration and use `handle.stateOf(session)`. The registry is a shared Host instance; registration should be owned by the domain package. To prevent state from entering every session summary, use `SessionProjectionSummaryExcluded<T>` in shared types and declare `wire.summary: false`. [Projection Summary Semantics](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-projection/README.zh.md#L96-L107)

**Business state and typed RPC.** Store run records in the business service. The following Host root service uses DSH's `storageDomain` to save the latest training state for each session, suitable for keeping data within the same DSH instance. To support multiple runs per session, key the table by `runId` and save ownership fields such as `sessionId` and `workspaceId`. Preset plugins for production Agents can depend on this Host service. Methods exposed to the Client use `@Remote`; the built-in `Agent` lookup sets the wire parameter to `agentId`, which the Gateway resolves on the Host before passing it to the method. Additionally, `@RemoteScope('agent', 'method')` first resolves the session scope, then looks up the service in the corresponding Context. Private services registered via Cordis `isolate` within presets must be handled by consumers in the same realm or explicitly accessed by the Host via `agentPresets.serviceFor`. [Domain Storage API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/storage/storage-domain/README.zh.md#L26-L69) · [Remote Programming Model](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/api-gateway.zh.md#L9-L65) · [Access Rules for Preset Private Services](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/README.zh.md#L54-L60)

```ts
import { Service, type Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { SessionId } from '@deepseek-ai/dsh-session/types'
import { defineDomain, domainTable, type Domain } from '@deepseek-ai/dsh-storage-domain'
import { Remote, TypertRemoteService } from '@deepseek-ai/dsh-typert-protocol'
import { z } from 'zod'

export interface TrainingState {
  readonly runId: string
  readonly phase: 'queued' | 'running' | 'completed' | 'failed'
  readonly completed: number
}

const runSchema = z.object({
  runId: z.string(),
  phase: z.enum(['queued', 'running', 'completed', 'failed']),
  completed: z.number().int().nonnegative(),
})

const runsSpec = defineDomain({
  name: 'training_status',
  version: 1,
  tables: { runs: domainTable(runSchema) },
})

export default class TrainingStatus extends TypertRemoteService {
  static inject = ['storageDomain']

  private domain!: Domain<typeof runsSpec>

  constructor(ctx: Context) {
    super(ctx, 'trainingStatus')
  }

  protected async [Service.init](): Promise<void> {
    const domain = await this.ctx.storageDomain.open(runsSpec)
    this.ctx.effect(() => () => domain.close(), 'training-status.close')
    this.domain = domain
  }

  async record(sessionId: SessionId, state: TrainingState): Promise<void> {
    await this.domain.table('runs').put(sessionId, state)
  }

  @Remote('status')
  status(agent: Agent, signal: AbortSignal): TrainingState | null {
    signal.throwIfAborted()
    return this.domain.table('runs').get(agent.session.id) ?? null
  }
}
```

During release, include domain packages in the Host TypeScript project references, export `./typert` and `./remote` as required by the generator, and include artifacts in `files`. Standard repositories trigger generation and builds on both sides via `pnpm run build`. Add the `/remote` contribution generated by this package to the `api-remotes` mount table of the Client composition. Business Clients declare `inject: ['remote', 'remote.trainingStatus']` and call `ctx.remote.trainingStatus.status(sessionId, signal)`. The UI controls entry visibility according to presets, while read/write permissions are validated by the Host Gateway and domain services. [Build and Remote Export](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/api-gateway.zh.md#L102-L122) · [Built-in Client Contribution Mounting](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/remotes/src/client/index.ts#L190-L219) · [Gateway Access Check](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/api-gateway.zh.md#L126-L138)

**Streaming RPC and file routing.** Training log tailing can use `@Remote({ name: 'follow', mode: 'stream' })`, where the Host method returns an `AsyncIterable<TrainingFrame>` and responds to the final `AbortSignal`; the Client iterates, cancels, and releases using the generated handle. Standard JSON queries use unary Remote. For byte responses, the Host can register precise Fetch routes via `ctx.connection.fetch.register`, or register `GET/HEAD` resources via `ctx.webServer.register` in a web host. The following demonstrates the resource signature with fixed information. Real artifact interfaces must also pass validated run identity, file identity, and reader permissions to the business service. [Streaming Remote conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/api-gateway.zh.md#L58-L65) · [Connection byte routing](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/file-upload/src/index.ts#L73-L87) · [Web resource routing](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/host/webserver/README.zh.md#L59-L71)

```ts
export const inject = ['webServer']

export function apply(ctx: Context): void {
  ctx.effect(() => ctx.webServer.register({
    kind: 'exact',
    path: '/task-workbench/version',
    auth: 'required',
    resource: async () => Response.json({ apiVersion: 1 }),
  }))
}
```

**Resource viewer.** Use `dsh-resource://<type>/…` to represent resources when they need to be read jointly by panels, references, and previews. Register a protocol provider in the Client; `open(address, {signal})` yields initial values and update frames, with cancellation upon subscription termination. Resource permissions are handled by the actual Host read interface. Resource tab definitions set `patterns` to claim addresses, receive `useTabInfo()` in the body, and subscribe via `useResource<'training-artifact'>(tab.navigation.address)`. The `readArtifact` function in the code is the read function connecting to the Gateway from the previous section, returning `RemoteResult<ArtifactView>` for this API. [Resource Plugin API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/resources/README.zh.md#L27-L69) · [Tab Resource Matching and Opening](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/client/ui-sidebar-right/README.zh.md#L83-L97)

```tsx
declare module '@deepseek-ai/dsh-client-ui-slots' {
  interface ResourceProtocolMap {
    'training-artifact': ArtifactView
  }
}

ctx.effect(() => ctx.resources.register<'training-artifact'>({
  protocol: 'training-artifact',
  async *open(address, { signal }) {
    yield await readArtifact(address, signal)
  },
}))

ctx.effect(() => ctx.sidebarRightTabs.register({
  id: 'training-artifact-preview',
  kind: 'training-artifact',
  patterns: ['dsh-resource://training-artifact/**'],
  title: () => 'Training Artifacts',
}))

function ArtifactPreview({
  useTabInfo, useResource,
}: PropsRuntime<'sidebar.right.pane.tab'>) {
  const { tab } = useTabInfo()
  const resource = useResource<'training-artifact'>(tab.navigation.address)
  if (resource.status === 'failed') return <p>Failed to read artifact</p>
  if (resource.status !== 'live') return <p>Waiting for artifact data</p>
  return <pre>{JSON.stringify(resource.value, null, 2)}</pre>
}

ctx.slots.inject('sidebar.right.pane.tab', () => ctx.slots.register({
  name: 'sidebar.right.pane.tab',
  key: 'training-artifact-preview',
}, ArtifactPreview))
// Business component calls ctx.sidebarRight.openResource(authorizedAddress)
```

### UI acceptance on two presets

- Start one session each with the built-in standard mode and `training-data`, verify that only the training session displays the entry point, and ensure it remains displayed according to the selected session after refresh and session switching. Verify preset switching in blank sessions and locking after the first round separately.
- The workbench opens the target preset from the user-selected workspace. Upon opening the right panel, verify that the tab's `sessionId`, the business `runId`, and the backend query reference the same record.
- Tool cards cover preparation, execution, completion, failure, and legacy records missing metadata. Session business card tests ensure correct state display after closing, refreshing, and pagination backfill.
- Use different connection identities to verify backend authorization for queries and actions. Cancel subscriptions when streaming pages close. Check slot, resource provider, and remote call listener disposers after reloading or unloading UI bundles.

## Host entry point and shared infrastructure

The same bundle can simultaneously inject Host plugins and Agent preset declarations. Register capabilities that need to be shared across multiple presets, Gateways, frontends, or external callers in the Host tree. The following approach uses services already mounted by the Host. If deploying a custom minimal profile, ensure these services are provisioned before enabling the corresponding consumer plugins. [Composition ownership rules](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/compositions.md#L71) · [Hierarchical mechanism for building profiles](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L15)

| Infrastructure | Implementation Entry and Syntax |
|---|---|
| LLM integration and default model deployment | Use the Host plugin to call `ctx.llm.registerAdapter(['route-id'], adapter)`. Configure `provider`, `model`, and optional `reasoningEffort` for `dsh-agent-default-model`. Sessions use `agent.model.select(selection)` or `session.selectModel`, set before request preparation. [Adapter Guide](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-an-llm-adapter.zh.md) · [Default Model](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/core/agent-default-model/README.zh.md#L28) |
| Agent Creation, Turn Loop, and Session Storage | Use the Host's `ctx.agents.create()` / `resume()` or the Session Controller. For custom storage, implement conventions such as `create/open/stat/list/export` from `SessionPersistence`. [Agent Creation and Resume](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/subsystems/core.zh.md#L45) · [Storage Conventions](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-persistence/README.zh.md) |
| Sandbox, Files, and Approvals | The Host assembles `ctx.sandbox`, `ctx.fs`, approval, and permission services. File operations include `fs/write-intent`, `fs/edit-intent`, `fs/delete-intent`, and `fs/observed`. Their scope depends on the provider and event dispatch. Preset-level business gating can use `ctx.tools.guard()`. [File Policy Events](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/fs/fs/README.zh.md#L67) · [Permission Service](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/interaction/permission-presets/README.zh.md#L62) |
| Shell, PTC, and Delegation Providers | The Host assembles actual execution and sandbox providers, which presets consume. Standalone persistent terminals or workflow engines can be grouped using `isolate`. Refer to `ShellExecutor` when implementing Shell independently; use `ctx.terminals.registerBackend()` for persistent terminal backends. [Shell Seam](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/shell/shell/README.zh.md) · [Terminal Backend Registration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/terminal/terminal/src/index.ts#L100) |
| Session Title | Call `ctx.sessionTitle.rename()` to explicitly update the business session title. The auto-title plugin registers `ctx.sessionTitle.register(provider)` with the Host, allowing only one provider at a time. [Title Interface](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/session/session-title/README.zh.md#L27) |
| External protocols and Web modules | The Gateway handles Remote calls and authentication. The Web Server manages pages and transport, while the Web Client loads browser modules. The SDK and ACP use their own stdio protocol entry points. [Startup and profile](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L44) · [Gateway](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/api-gateway.zh.md) |
| Plugin Management, Diagnostics, Hot Reload | The profile mounts the plugin manager and HMR, exposing tool entries according to presets. During validation, check valid configurations and running plugin states. [Plugin Manager](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/boot/plugin-manager/README.zh.md) · [Hot Reload](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/boot/hmr/README.zh.md#L24) |

### Allow business entry to specify presets

Web components create or enter a matching empty session via `ctx.uiWorkspace.startSession(workspaceId, { agentPreset: 'training-data' })`. Server-side API creation requests can explicitly pass `workspaceId` or `cwd`, as well as `agentPreset`. After creation, use the returned `sessionId` to associate tasks. `session.selectModel` records the session selection and simultaneously saves it as the profile default in the background. If the business requires fixing the model for a single production or training run while avoiding modification of deployment defaults, use `agentOptions` or `agent.model.select()` from a trusted entry point, and verify the selected model routing in advance. [Session Creation Inputs](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/session-controller/src/types.ts#L268) · [Model Selection and Save Behavior](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/session-controller/src/commands.ts#L160)

If you implement your own Agent creation entry point, the Registry can bind Agents to presets during the pre-release `setup`. The following snippet demonstrates the **creation** sequence, where `sessionId` is an assigned `SessionId`. For workspace archiving, permission defaults, recovery, and concurrent creation control, use the standard Session Controller. Recording the initial model, preset, and permissions is handled by their respective public interfaces. [Web Agent Creation Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/api/session-controller/src/agent.ts#L437) · [Registry Mount Implementation](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/src/index.ts#L290)

```ts
const presetId = 'training-data'

await ctx.agents.create({
  sessionId,
  meta: { cwd: workspacePath, agentPreset: presetId },
  agentOptions: { provider, model },
  setup: async (agentCtx) => {
    await ctx.agentPresets.mount(agentCtx, presetId)
  },
})
```

The SDK's `createSession()` directly creates an Agent using Host tool combinations. The headless entry point has independent creation/resume logic and explicitly intercepts session resumption with presets. When running training tasks via Python or CLI, there are two executable paths: call the session API of the assembled Web Host and record the job id and `sessionId` in the training system. Alternatively, assemble shared tool capabilities directly in a dedicated profile, extend the SDK/runner's creation and resume paths, and then support named presets. Adding a single Registry line or a Web overlay alone cannot connect to the SDK's `setup`. [SDK Creation Path](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/sdk/server/src/server.ts#L562) · [Headless Resume Limitations](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/headless/src/index.ts#L200)

### Launch specified presets via scheduled and external events

Scheduled deliveries can be saved via the Host's `ctx.schedule.create()`. In the example, `kind: 'new'` creates a new session each time, `create.agentPreset` specifies the preset, and `create.cwd` specifies the workspace directory. Changing to `new_once` allows subsequent deliveries to reuse the session created initially. Presets can provide model entry points via `dsh-tool-schedule`. [Scheduled Task API](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/schedule/schedule/README.zh.md#L44) · [Call Types](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/schedule/schedule/src/types.ts#L344)

```ts
await ctx.schedule.create({
  title: 'Training Artifact Inspection',
  prompt: 'Inspect the newly generated training data batch and record the quality control receipt.',
  timing: {
    kind: 'cron',
    cron: { expression: '0 2 * * *', time_zone: 'Asia/Shanghai' },
  },
  target: {
    kind: 'new',
    create: { cwd: '/absolute/path/to/project', agentPreset: 'training-data' },
  },
})
```

The Webhook path requires the Host to assemble a trusted event adapter and `webhookRuntime`. Rules are registered via `ctx.webhookRuntime.register(rule)`, where `run(delivery, signal)` returns `null` or a request containing `workspacePath`, `title`, `prompt`, `agentPreset`, and `permissionPreset`. The current implementation executes rules for each delivery; if the task system requires idempotency, record accepted deliveries using a validated delivery id or business idempotency key. The GitHub review example demonstrates complete registration and deployment. [Webhook Rules and Requests](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/experimental/webhook/README.zh.md#L24) · [Complete Configuration and Rule Examples](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/user/guide/github-review.zh.md)

## Combination examples of evaluation and training presets

Provide two declarations, `data-evaluation` and `training-data`, within a single bundle. Each declaration has its own Persona, Skill sources, commands, and business tools. Both presets can consume the Host's task service, artifact storage, and the same Web Client:

| Component | Evaluation Preset | Training Preset |
|---|---|---|
| Run instructions | Evaluation protocols, scoring, and reporting evidence | Training data protocols, version records, production, and failure classification. |
| Scoped Tools | Scenarios, annotations, questions, run evaluations, queries, and report exports | Data production, validation, training submission, and status queries |
| Per-round Context | Evaluation run, data version, combinations, and scoring protocol | Batch ID, publication purpose, collection configuration, trained model, and previous round receipt |
| Business Validation | Server-side validation of evaluation configuration and dataset versions, saving benchmark results | Server-side queries partitions and validation results based on trusted records, submitting training tasks with idempotency keys |
| Web Workbench | Start `data-evaluation` sessions, displaying evaluation stages and reports | Start `training-data` sessions, displaying data batches, training jobs, and regression metrics |

Simulator gRPC connections can be attributed to shared Host business services, invoked by individual Tools in presets. Tools return small structured receipts, reading images, logs, and model artifacts by business run ID. Agent session logs and training service task states are persisted separately, correlated by `sessionId`, `runId`, data version, and model version. Data production, training, and regression evaluation can be replayed based on this. [Tool Execution Specification](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/cookbook/adding-a-tool.zh.md) · [Session Events and Runtime State](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/architecture.zh.md#L69)

### Launch evaluation and training from the same configuration

Below is a local overlay. It reuses the `count_artifacts` tool module and Skill files from this manual, providing workflows for two tasks with different scan roots. Replace `C:/path/to/deepseek-harness/` in the examples with the actual DSH source root directory. Each Skill root creates its own `<skill-name>/SKILL.md`. The complete Web workbench package follows the manifest in 'Web Interface, Business RPC, and Session State' and can be installed in the same bundle patch as these two preset declarations.

```yaml
- insert:
    - id: preset-data-evaluation
      name: '@deepseek-ai/dsh-agent-preset'
      config:
        id: data-evaluation
        name: Data Evaluation
        plugins:
          - id: persona
            name: '@deepseek-ai/dsh-persona'
            config:
              prefix: You are responsible for data evaluation. Report citing evaluation protocols, source references, and result receipts.
          - id: artifact-tools
            name: 'file:///C:/path/to/deepseek-harness/examples/training-preset/artifact-tools.ts'
          - id: skill-filesystem
            name: '@deepseek-ai/dsh-skill-filesystem'
            config:
              includeDefaultRoots: false
              customSkillDirs:
                - 'C:/path/to/deepseek-harness/examples/training-preset/skills/eval'
          - id: tool-skill
            name: '@deepseek-ai/dsh-tool-skill'

    - id: preset-training-data
      name: '@deepseek-ai/dsh-agent-preset'
      config:
        id: training-data
        name: Training data production
        plugins:
          - id: persona
            name: '@deepseek-ai/dsh-persona'
            config:
              prefix: You are responsible for training data production. Reports must cite data versions, validation results, and artifact IDs.
          - id: artifact-tools
            name: 'file:///C:/path/to/deepseek-harness/examples/training-preset/artifact-tools.ts'
          - id: skill-filesystem
            name: '@deepseek-ai/dsh-skill-filesystem'
            config:
              includeDefaultRoots: false
              customSkillDirs:
                - 'C:/path/to/deepseek-harness/examples/training-preset/skills/train'
          - id: tool-skill
            name: '@deepseek-ai/dsh-tool-skill'
```

Save the first TypeScript example from 'Tool Authoring, Visibility, and Execution Policies' as `artifact-tools.ts`. In the Skill within the training directory, include an explicit instruction: extract the manifest from the input and call `count_artifacts({ items })`, then report the `count` returned by the tool. After creating a new training session, use this Skill to check three items: RGB, depth, and segmentation masks. Verify the tool result `{"count":3}` and ensure the Skill list in the evaluation session does not scan the training directory. Replace actual evaluation and training operations with their respective business tool lines. [Declaration reference](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/README.zh.md#L25) · [Skill discovery and scope](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/skill/skill-filesystem/README.zh.md#L34)

## Acceptance Steps

1. **Check declarations.** Verify that preset declarations exist in `--dump-config`, `config.id` is unique, and used lines have correct package names and configurations. The Web preset list should display names. Use a copy with intentionally missing dependencies to confirm that diagnostics can locate the failing line.
2. **Check scope.** Create new standard, evaluation, and training sessions, sending one message to each. Verify that visible tools, Skills, commands, and system prompts match expectations. Open two sessions with the same preset and verify that their business states do not cross-contaminate.
3. **Check calls and cancellation.** Verify results for success, invalid parameters, business rejection, service failure, and cancellation during execution. PTC combinations also verify that calls within `run_code` pass through the same gate.
4. **Check lifecycle.** Switch presets for empty sessions, then start the first round. Verify with a new session after modifying definitions. Restart in the test environment and restore old sessions, observing if current definitions and historical business records meet expectations.
5. **Check the interface.** Open sessions with different presets, confirming dedicated buttons and panels, session switching, refresh, and session recovery. Resource access must be validated by session and workspace even when calling business APIs directly.
6. **Check parallelism and retries.** Submit the same training business request twice. When retrying via UI and Agent separately, the training service should deduplicate based on the business key. Cancellation, resumption, and batch failures must allow reading ownership and results from records.

[Preset Registry Tests](https://github.com/deepseek-ai/deepseek-harness/tree/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset-registry/tests) · [Web Preset Selection Tests](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/apps/web/tests/agent-preset-selection.e2e.ts) · [Toolchain Tests](https://github.com/deepseek-ai/deepseek-harness/tree/39163dd30f703a79079e2d2446545cff3c453738/packages/core/tools/tests)

## Verify by package and interface

- [Raw configurations for the four built-in presets](https://github.com/deepseek-ai/deepseek-harness/tree/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets) provide copyable plugin assemblies, groupings, and dependencies.
- [Full plugin package directory](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/preset/agent-preset/skills/dsh-doc/references/packages.md) lists Cordis plugins in the repository, their paths within the version, whether they receive Config, and their responsibilities. Before adding packages from the directory to a preset, verify if they can be mounted by the preset based on their dependencies and registration scope.
- The [Configuration Field Catalog](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/config-catalog.zh.md) is the entry point for looking up fields, defaults, and scopes for specific plugins. The [Model Tool Catalog](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/docs/tool-catalog.zh.md) covers tool names, parameter schemas, dependencies, and side effects.
- When filtering existing plugins, first read their `README.zh.md`, then examine the entry's `Config`, `inject`, actual `apply` registration points, or class service names. For implementations under `experimental`, verify their API, loading scope, event writing, and client counterparts against the declarations and tests of the selected version. Generic Codex/Claude Code hooks bridges are also in this group; the process-level `configPath` is read at load time. [Codex Hooks Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/experimental/hooks-codex/src/index.ts#L48) · [Claude Code Hooks Configuration](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/experimental/hooks-claude-code/src/index.ts#L47)

## All assembly lines for four built-in presets

The table lists all sub-entries from the four YAML files in the fixed commit, traversing each explicit group. There are **35 distinct module names or Loader built-in names**. Cells contain the line IDs from the declarations. The Configuration Field column lists only fields actually overridden in the YAML; see the configuration catalog for field types and default values. Opening the corresponding source file provides copyable YAML including platform conditions, isolation structures, and full configuration. [standard](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/standard.patch.yml) · [ptc](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/ptc.patch.yml) · [minimal](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/minimal.patch.yml) · [cordis](https://github.com/deepseek-ai/deepseek-harness/blob/39163dd30f703a79079e2d2446545cff3c453738/packages/bundle/web-app/presets/cordis.patch.yml)

| Plugin name, omitting `@deepseek-ai/` package prefix | standard | ptc | minimal | cordis | Configuration fields actually overridden in the preset |
|---|---|---|---|---|---|
| `dsh-agent-instructions` | `agent-instructions` | `agent-instructions` | — | `agent-instructions` | `maxBytes` |
| `dsh-command-compact` | `command-compact` | `command-compact` | `command-compact` | `command-compact` | — |
| `dsh-command-goal` | `command-goal` | `command-goal` | — | `command-goal` | — |
| `dsh-compaction-basic` | `compaction-basic` | `compaction-basic` | `compaction-basic` | `compaction-basic` | — |
| `dsh-compaction-tool-result-pruner` | `tool-result-pruner` | `tool-result-pruner` | — | `tool-result-pruner` | `thresholdChars`, `headChars`, `tailChars` |
| `dsh-persona` | `persona` | `persona` | `persona` | `persona` | `prefix`, `complete`, `includeRuntimeContext` |
| `dsh-plan-mode` | `plan-mode` | `plan-mode` | — | `plan-mode` | `section` |
| `dsh-plugin-manager/tools` | `tool-plugin-manager` (conditional) | `tool-plugin-manager` (disabled) | — | `tool-plugin-manager` (conditional) | — |
| `dsh-plugin-market/tools` | `tool-plugin-market` (disabled) | `tool-plugin-market` (disabled) | — | `tool-plugin-market` (conditional) | — |
| `dsh-skill-filesystem` | `skill-filesystem` | `skill-filesystem` | — | `skill-filesystem` | `customSkillDirs` |
| `dsh-terminal` | — | — | `pty` | — | — |
| `dsh-terminal-bash` | — | — | `terminal-bash` (conditional), `terminal-pwsh` (conditional) | — | `timeoutMs`, `shellDialect` |
| `dsh-time-context` | `time-context` | `time-context` | — | `time-context` | — |
| `dsh-tool-ask-user` | `tool-ask-user` | `tool-ask-user` | — | `tool-ask-user` | — |
| `dsh-tool-bash` | `tool-bash` (conditional) | `tool-bash` (conditional) | — | `tool-bash` (conditional) | — |
| `dsh-tool-bash-persistent` | — | — | `persistent-bash` (conditional) | — | `timeoutMs`, `description` |
| `dsh-tool-cordis` | — | — | — | `tool-cordis` | — |
| `dsh-tool-executor-ptc` | — | `tool-executor-ptc` | — | — | — |
| `dsh-tool-fs` | `tool-fs` | `tool-fs` | `tool-fs` | `tool-fs` | `applyPatch`, `read`, `readImage`, `write`, `edit` |
| `dsh-tool-fs-search` | `tool-fs-search` | `tool-fs-search` | — | `tool-fs-search` | `sampleOverCapGlobResults` |
| `dsh-tool-goal` | `tool-goal` | `tool-goal` | — | `tool-goal` | — |
| `dsh-tool-jobs` | `tool-jobs` | `tool-jobs` | — | `tool-jobs` | — |
| `dsh-tool-office` | `tool-office` | `tool-office` | — | — | — |
| `dsh-tool-present` | `present` | `present` | — | `present` | — |
| `dsh-tool-pwsh` | `tool-pwsh` (conditional) | `tool-pwsh` (conditional) | — | `tool-pwsh` (conditional) | — |
| `dsh-tool-pwsh-persistent` | — | — | `persistent-pwsh` (conditional) | — | `timeoutMs`, `description` |
| `dsh-tool-schedule` | `tool-schedule` | `tool-schedule` | — | `tool-schedule` | — |
| `dsh-tool-skill` | `tool-skill` | `tool-skill` | — | `tool-skill` | — |
| `dsh-tool-subagent` | `tool-subagent`, `tool-subagent-fork` | `tool-subagent`, `tool-subagent-fork` | — | `tool-subagent`, `tool-subagent-fork` | `provider`, `toolName`, `modelSelection`, `modelDiscovery` |
| `dsh-tool-subagent-control` | `tool-subagent-control` | `tool-subagent-control` | — | `tool-subagent-control` | `interrupt` |
| `dsh-tool-todo` | `tool-todo` | `tool-todo` | — | `tool-todo` | `allowParallelInProgress` |
| `dsh-tool-web` | `tool-web` | `tool-web` | — | `tool-web` | `fetch`, `searchTimeoutMs` |
| `dsh-tool-workflow` | `tool-workflow` | `tool-workflow` (disabled) | — | `tool-workflow` | — |
| `dsh-workflow-ptc` | `workflow-ptc` | `workflow-ptc` (disabled) | — | `workflow-ptc` | `provider` |
| `cordis:group` | `planning`, `compaction`, `delegation` | `planning`, `compaction`, `delegation` | `compaction`, `persistent-shell` | `planning`, `compaction`, `delegation` | — |

## Template purpose and contract version

- Formal evaluation selects task templates via `benchforge_pipeline_catalog(section="templates")`. The receipt includes `contract_id`, `contract_version`, and `production_readiness`. Use `executable_only=true` to filter for versions bound to formal scoring programs.
- Synthetic training selects generation configurations via `benchforge_spatial_catalog(section="templates")`. The receipt returns the measurement contract, version, and generation configuration. Equivalent old IDs remain queryable and generatable. Local walks for shortest paths and full-map inputs share the scoring contract, each retaining evidence variants.
- Training and evaluation share the template registry. Delivered questions are filtered from the unified question bank by purpose; synthetic training configurations require formal admission procedures before entering official evaluation.
