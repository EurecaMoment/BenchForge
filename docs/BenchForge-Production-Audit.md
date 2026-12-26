# BenchForge Production Bottleneck Audit and Continuous Remediation

## 0. Secondary Review Conclusions and Execution Rulings

This round compares the original audit, two versions of the S2 plan, and the current source code working tree (242). Sections 4–6 retain the original 37 item numbers and historical evidence; the table below provides the execution judgment for this round. Some implementations have entered the working tree, but deployment and production effects are still determined by actual runtime receipts.

### 0.1 Item-by-Item Rulings for the Original 37 Items

| ID | Judgment | Scope Determined This Round |
| --- | --- | --- |
| P0-01 | Must Fix | Normal waits should suspend, specific missing items should enter repair, and completion events should wake up only once. Modify along existing host state, observation records, and original owner. |
| P0-02 | Must Fix | The source code now distinguishes between collection indices, missing provenance, and scenario out-of-bounds. Complete the automatic linkage from raw observations to template evidence, first validating with the original 62 valid observations and supported answer programs. |
| P0-03 | Must Fix | Freeze generator, entry, dependency, and shard versions on existing template admission and sub-session handoffs, merging according to the plan. |
| P0-04 | Must Fix | Current candidates may be entirely skipped due to the job's `stalled_devices`. Write out blocked reasons when candidates are exhausted; health recovery should re-participate in allocation by device generation, continuing the committed view of the original job. |
| P0-05 | Must Fix | Let actual device identity, leases, effective capabilities, and isolation status determine admission. Accept historical dashboard count deviations and scheduling errors separately. |
| P0-06 | Must Fix | Move common rules to the earliest stage; change S5 item-by-item replay and manual blind review arrangements to batch checks and spot checks by question type. Retain formal standards for question ground truth, solvability, and evidence necessity. |
| P0-07 | Must Fix | First validate actual loaded versions, typical real requests, legacy artifact reads, and rollbacks on existing build and rolling release paths. |
| P1-01 | Converge | Existing S2 partial receipts are available for S3 pre-checks. First, have one independent shard reuse the existing path to measure actual wall-clock savings; use current authorization for formal gating. |
| P1-02 | Converge | Retain three rounds of review and the existing early user continuation entry. The three rounds still check current identity, source validity, and user instructions, sharing completed domain check results. |
| P1-03 | Must Fix | Time compression has been measured. First, reduce redundant large tool outputs, long reports, and large image injections, continuing based on formal receipts, then decide whether to modify the summarizer based on actual compression of the long tail. |
| P1-04 | Must Fix | Share waiting and wake-up logic with P0-01. Statistically track time that actually blocks executable work, recording user wait time and parallel execution time separately. |
| P1-05 | Must Fix | Reuse existing runs, native jobs, and review states for reload reconciliation. First cover duplicate submissions and missed deliveries most likely to occur after reload. |
| P1-06 | Converge | First reuse the invariant object layer and independently save camera configurations, using one large USD to validate cross-machine import and rollback benefits. |
| P1-07 | Converge | Prioritize solving measured cold starts with same-snapshot residency and camera position affinity. Object-level BVH and complex cross-card caching are decided based on remaining overhead. |
| P1-08 | Must Fix | Deliver complete and qualified native RGB directly with ground truth. Only supplement rendering when geometry-only or tasks require other backends, retaining corresponding alignment checks. |
| P1-09 | Converge | First use itemized timing to locate the 347-second long tail. Geometric pre-checks and real physics manage their own task conditions; modify algorithms only after timing identifies the operator. |
| P1-10 | Must Fix | Align requests, actual execution, and receipts using capabilities and frozen parameters. Promote image quality tiers based on perceptibility and quality measurements. |
| P1-11 | Decide by Experiment | The user has specified SMD comparison, so retain this validation. Test formal outputs with 1024 + dual 2K and 1536 + dual 4K, then use native 1024 at the same specification as a control to isolate LoRA benefits. |
| P1-12 | Converge | First address measured heavy UV, hole-filling, registration, and downstream geometry costs. Only stagger parallelism when exploitable gaps appear in the existing queue. |
| P1-13 | Converge | First let healthy, compatible, and idle cards take over existing queues, recording role switching costs and actual backlog, then adjust preemption or prediction strategies. |
| P1-14 | Must Fix | Share observation connections and saved snapshots, handling single-shard timeouts independently; progress events trigger continuation, while regular heartbeats are used for health detection. |
| P2-01 | Decide by Measurement | First reuse existing in-operation caches and the S3 frozen ledger. If cross-retry re-verification within the same shard enters the critical path, then save shard check receipts. |
| P2-02 | Converge | Merge into P0-03, prioritizing existing template offsets, shards, and question indices, fixing based on affected templates. |
| P2-03 | Decide by Measurement | Prioritize reusing saved real episodes and measurements. Only implement a resident pool if isolated subprocess startup takes significant time and state isolation regression tests pass. |
| P2-04 | Must Fix | Fix formal artifact references and workspace resolution to avoid errors and redundant work caused by path guessing, maintaining original owner boundaries. |
| P2-05 | Converge | Provide specific selectors, objects, and valid fields on error. Queries directly reuse existing evidence structures. |
| P2-06 | Must Fix | Remove fake ready SAM3 instances based on actual progress. The normal path is already sub-second; accept health fixes and same-image batch uploads separately. |
| P2-07 | Mandatory | Add stage budgets for no-progress and non-indefinite extension; on timeout, first query the original provider ID; count connection, query, and execution retries separately. |
| P2-08 | Convergence | The 365-topic base table is already in the source code; prioritize completing the actual pipeline for gaps in retrieval to available layouts, states, templates, and assets. For candidate queries, first implement known batch re-queries; upgrade indexes based on actual access volume. |
| P2-09 | Convergence | Perform real verification for the first release; subsequently, reuse registration results only for assets that are frozen, have the same permissions, and share the same specifications. Share the same registration receipt with P1-12. |
| P2-10 | Determine via Measurement | 512 fsyncs is the theoretical upper limit for a specific path. First measure actual latency and interruption recalculation costs, then select the persistence granularity. |
| P2-11 | Convergence | For already compressed media, prioritize trying ZIP_STORED; for lossless Zstd arrays, perform byte round-trip validation according to existing read/write contracts. Share packaging inputs, while keeping each official package independently readable. |
| P2-12 | Determine via Measurement | First leverage the existing version index and measure directory entries and latency per scan; only integrate a write manifest if there is actual benefit. |
| P2-13 | Convergence | Directly reuse existing offsets for opening single questions, attachments, and answer jumps. Add filtering indexes only if common filters cause actual read amplification. |
| P2-14 | Determine via Measurement | First reuse existing shared file references and connections; only change the corresponding proxy boundaries if actual concurrency leads to throughput degradation or memory peaks. |
| P2-15 | Convergence | Share health status with P0-05; first fix false downgrades during refresh and snapshot expiration. Determine the extent of probe merging based on existing frequency and cost. |
| P2-16 | Determine via Measurement | First record scan latency; prioritize having tasks with declarable outputs return manifests directly. Continue using existing controlled scans for arbitrary legacy tasks until measurements prove the need to change the execution entry point. |

### 0.2 Over-remediation and Existing Implementation

- **Orchestration should reuse the existing single source of truth for runs.** P0-01 and P1-04/05/14 jointly fix waiting, observation, and recovery. P0-04/05, P1-13, and P2-06/07/15 share existing scheduling, health, and retry infrastructure. First fix their respective error branches and testable state transitions. Only expand the persistent dispatch mechanism if the existing runner or queue cannot fulfill its duties under real concurrency.
- **Reuse is scoped to formal boundaries.** S3 freezes the collection; S4 already supports reading verified collection and template shard offsets; S5 has per-question recovery logs and dependency file version checks. First pass results across existing receipts, then add caching for computationally redundant operations confirmed by measurement. Only persist artifacts that require cross-failure recovery, cross-consumer sharing, or mandatory traceability. Local re-verification of independent objects must cover affected occlusion, lighting, contact, and cross-view relationships.
- **The original S2 plan has partial source code foundations.** In the 242 working tree, there are 365 topic resources numbered 0–364, with existing topic quotas, layout and state identities, multi-image parameters, and reference_instances records. First verify whether real entry points can load these changes, whether counting is correct for the same layout, whether retrieval actually consumes the VLM version, and under what conditions new assets are created. Continue to complete evidence for the three production entry points, module assembly, and key objects. Diffusion-based image completion retains generation sources and is used only for design and asset review. Official annotations are taken from accepted simulation observations.
- **Avoid writing user acceptance criteria as hard thresholds for the entire library.** 89 items, 1,000 entries, 32 cards, and three rooms are the official scale/control targets for this iteration; daily operations take quotas from their respective S1 plans. VLM always performs full-image instance counting and detailed referring expressions before retrieval; only hard-to-identify and evidence-critical objects receive additional local views. Asset and collection budgets are based on task evidence; model tiers, mesh face counts, texture tiers, and native sensor frequencies are decided separately.
- **Allocate sampling budgets based on risk and change surface.** Avoid full combinatorial layer-by-layer sampling of templates, topics, camera positions, asset tiers, and difficulty levels. Cover new rules, key semantics, and difficult boundaries, while retaining reproducible batch random sampling. Samples and receipts from the previous stage are reused only when public materials, question semantics, generators, and applicable distributions are compatible. Expanded checks for doubts are limited to affected shards or rule families.
- **Separate experimental paths from confirmed defects.** Deployment of SMD, attention replacement, object-level BVH, CPU PhysX pooling, and checkpoint batch writing is determined by production readiness or actual performance deltas. Retain effective shared-disk fast transfer, sub-second SAM3, and TRELLIS caching. Effective GPU fault isolation and job card-switching capability constitute scheduling acceptance; hardware resets and 32-GPU sustained stress tests are executed independently in dedicated windows.

Primary source code locations for this round: `production_stages.py:186–251` (S3 classification), `runner.py:73–109,280–312,473–495` (validated inputs, gates, and pre-checks), `delivery_quality.py:248–260,358–392,413–505` (S5 contracts and recovery logs), `production.py:652–768` (sub-packaging and quality status), `scene_quotas.py`, `catalog/themes.py`, `contracts/layout_identity.py` (existing themes and identities), `storage/dataset_partitions.py:17–35` (partition ranges), and `storage/operation_outputs.py:237–255` (staging).

### 0.3 Acceptance Criteria to Supplement in the Report

1. **Perform evidence supply verification for all mandatory templates first.** S1 must bind collection, native capabilities, answer programs, public answer materials, and shard quotas item by item. Explicitly identify tasks lacking native capabilities, visible evidence, or stable oracles. S3 continues to accept based on template evidence, separately counting the number of reusable observations from the original 62 and the actual per-question evidence generated. New S1 missing items must return before GPU allocation, applying allowed remediation paths.
2. **Separate ground-truth correctness from public solvability.** S3 computes ground truth from native data in batches. For S4, determinable question types are solved or verified for unique answers, numerical margins, labels, and option mappings using public materials and independent rules; programmatic verification requires evidence ablation. Free-form semantic queries and cases where material necessity is hard to determine programmatically enter independent model sampling or anomaly review. Template-level changed/invariant status serves as regression; instance-level valid controls are batch-generated where possible, while those requiring real state changes reuse valid states or supplement corresponding evidence. Questions lacking hard task evidence remain in the repair queue. Public solvability review uses inputs actually received by the evaluation side, with scoring and gold-standard comparison executed independently. Model errors serve as review signals, judged as ambiguity, missing information, or difficulty based on evidence. For confirmed defects, perform a full re-check of applicable questions, fix via affected stages, and have S5 aggregate valid receipts and cross-shard rules.
3. **Warn on approximate duplicates first, then adjudicate based on lineage and evidence.** Existing layout fingerprints use origin normalization and 2 cm quantization. Rotations, minor perturbations, and object ID changes require verifiable merge regressions; similar layouts and prompts are adjudicated via candidate review to avoid incorrectly merging scenarios with task distinctions. Existing partition claims are bounded by workspace namespace; isolation of training and evaluation for shared layouts requires cross-run and cross-workspace checks within their formal visibility scope.
4. **Unify submission for entire S5 delivery batches.** Currently, ZIP single files use temporary names and atomic replacement, while quality reports are updated first and packages are written separately. Clearly define the unique receipt and release point permitting formal delivery display. After interruption, resume writing incomplete packages from the manifest, ensuring previous complete deliveries remain readable. Inject a single packaging or release failure to verify consistency of public packages, private answer packages, training package eligibility, respective authorizations, versions, and workbench status.
5. **Protect local disk and impose resource constraints on queuing.** This round, the 242 root disks remain at 92% usage with 37 GB remaining, and /tmp is on the root disk. Existing scoped staging uses `TemporaryDirectory` without a specified directory. Verify the actual service `TMPDIR`, use existing data disk conventions for large staging and delivery files, and manage expired unreferenced generations based on capacity/retention policies. Reject new heavy tasks when space is insufficient, providing release conditions. Shard delivery is simultaneously constrained by GPU, CPU, memory, disk, and queue capacity.
6. **Decompose the 20-minute target into a real critical path budget.** The historical five-stage audit totaled 907 seconds. If fully serial, the remaining wall-clock time within the 20-minute window is only 293 seconds. The current formal contract permits S3 pre-checks for accepted scenarios, while formal S3 remains gated by S2. Separately record wall-clock times for automated audits and user-initiated early continuations to first verify which legitimate preparations actually overlap. Using the same formal production serial run, original job, scenario, template, and quality receipts, list queuing, computation, audit, retry, publication, and cumulative critical path for each segment. Restore the baseline from the original audit small sample (S3: 3.29s, S4: 5.04s, S5: 9.41s, medians of successful samples only). Report cold asset vs. hot reuse ratios, P50/P95, incremental qualified artifacts, and compute per qualified question. Validate the 20-minute target against actual qualified publication results.
7. **Validate real entry points before and after deployment.** Use existing real sessions and artifacts to validate BenchForge presets, sandbox workspaces, state projections, answer graphs, S3 native/derived annotations, and S5 delivery. Verify actual loaded component versions and effective capabilities. Mark paths as live only after source code existence is confirmed via real entry points and receipts.

### 0.4 Delivery Sequence Determining Subsequent Performance Investment

First, establish end-to-end flow for S3, S4, and S5 using original production sessions and generated artifacts, recording supply gaps, actual admission, and publication results for each. In parallel, fix issues directly impacting production, such as DSH waits, GPU attribution, and fault-driven card swaps. Reuse the original three rooms and existing high-spec baselines for performance comparisons, prioritizing known bottlenecks like USD/geometry cold loads, redundant redraws, context compression, and asset post-processing. Use a 32-card formal run to test the 20-minute target for 1,000 qualified questions across 89 tasks, determining remaining experiments and scaling work based on the actual critical path.

## 1. Document Maintenance

- Audit baseline: 2026-12-20 UTC, dual machines 242/243, BenchForge `develop-tianshu` (Git HEAD at audit time was `eb004fd`; the actual working tree contained uncommitted changes, with version discrepancies between the running DSH bundle and source code).
- Audit scope: 219 readable DSH sessions, 902 open dialogue turns, detailed statistics for the most recent 42 sessions, plus same-day online services, native receipts, formal acceptance files, and source code.
- Production target: 32 cards, full S1–S5, covering 89 SpatialTree tasks, formally delivering 1,000 qualified questions within 20 minutes. Calculate throughput based on formal acceptance and actual delivery.
- Priorities: P0 for production blockers, state errors, or untrustworthy critical artifacts; P1 for severe throughput losses; P2 for efficiency issues accumulating with scale.
- Status: Confirmed (supported by field data or receipts), Source Risk (logic holds, but trigger or timing measurements are missing), Fixed Pending Verification, Verified Improvement. For future updates, directly modify the corresponding issue entries, retain issue numbers, and register new evidence and conclusion changes at the end of the document.
- This document is an audit and remediation plan. Each piece of evidence represents an observation at the time of the audit. New implementation items are marked as pending implementation and acceptance. Future updates will specify concrete run versions, real jobs, test times, metrics, and evidence links.
- This revision is based on the user-provided original full-chain audit, two historical versions of the "BenchForge S2 Complete Remediation Plan," and the 365-topic list, retaining 37 issue numbers across P0/P1/P2. Items are organized by responsible stage, changes, reuse/recovery, and acceptance to facilitate continuous updates.

## 2. Audit Baseline and Production Status at the Time

The original problematic session in the audit was `session-d0201d16-e4d5-4806-a84b-104a23f28fdb`, and the original formal run was `pipeline_run_r2`. Round 15 ended abnormally due to eight automatic continuations triggered by the same progress state. Subsequent audit readings confirmed that S2 had formally completed 20/20, with the campus scenario supplemented by a passing receipt from `sf_c586607d354d4ed9.scene0` revision 0.

S3 submitted 62 real RGB-D collection records, all with top-level task_id/revision belonging to accepted scenes. The records use `benchforge.collection-evidence/v1` but lack the provenance and template_id required for per-question evidence. All 62 records were formally rejected by S3, leaving formal admission at 0/1,000. The error report attributed structural issues to scene_revision. A production sub-session is organizing evidence files compliant with the contract; as of the 2026-12-20 audit review, the formal runner had not confirmed S3 completion.

S4's historical 478 static questions previously failed reproduction due to inconsistent family generator copies, with three rebuilds yielding 328, 364, and 328 items respectively. The latest audit read a local QA report showing 453 static questions, 49 valid static templates, and a total quota gap of 547 items; including closed-loop candidates, there were 516 items, of which 63 were excluded. C55-T01 still exhibits option position shortcuts, so local drafts cannot be counted toward formal delivery. S5 has no complete formal pass receipt yet.

| Observed Issues | Actual Results at Audit Time |
| --- | --- |
| Auto-resume failures at same progress | 11 occurrences across 5 sessions |
| Context compression | 398 starts, cumulative ~8 hours 57 minutes, recent P95 435 seconds |
| Historical cross-session permission anomalies | 29 occurrences, improved in revised samples |
| GPU readiness statistics | Actual 6 mixed-rendering executors, summary reported 4 |
| Full USD compilation after local scene modifications | 66.3, 151.2 seconds |
| Cold scene geometry/BVH | 82.10 + 28.40 seconds |
| Parallel generation and registration of two assets | ~187 seconds |
| Default review for S1–S5 | 907 seconds |
| Original 1000-item formal run | S2 20/20, S3 0/1000 (audit time snapshot) |

Cumulative session/model/wait times may overlap concurrently. Local execution time, phase wall-clock time, and end-to-end critical path should be tracked separately. All historical figures below are audit baselines and do not reflect post-revision launch performance.

## 3. Shared Production and Quality Architecture for S1–S5

**All phases rely primarily on programmatic batch quality checks, supplemented by model-based stratified sampling and anomaly review.** Qwen handles requirement understanding, task selection, planning, generation, and necessary judgments, while BenchForge production tools handle execution, computation, receipt persistence, scheduling, and aggregation. Programmatic checks are performed as early as possible when relevant artifacts are formed. Existing phase self-checks and user reviews read actual quality receipts and verify current versions.

### 3.1 Execution Responsibilities

| Phase | Primary Responsibility for Programmatic Batch QC | Model Sampling and Anomaly Review | Formal Artifacts |
| --- | --- | --- | --- |
| S1 Planning | Validate quota and evidence supply for each task and template in the current plan; verify 89 tasks item-by-item for thousand-question acceptance. Check template semantic contract structure, parameter and scorer executability, volume/difficulty/layout/state quotas, and satisfiability of collection evidence and resource capabilities; reuse accepted template versions | New templates, measurement semantic changes, and contract conflicts; typical and boundary questions for independent semantic review | Executable plan, template/generator/scorer/checker versions, evidence requirements, and quotas |
| S2 Scenes | Batch verify instance identity, geometry/UV/PBR, projection, dimensions, support, interpenetration, clearance, connectivity, stability, and camera coverage; screen actual renders using programmatic criteria such as exposure, mask visible area, and contour/depth consistency | Stratified sampling of real frames by theme, generator, asset, and render tier; targeted review of text-image contradictions, low-confidence matches, anomalous materials/shapes, and visual realism concerns | Accepted SceneProgram revisions, assets and states, physical and visual quality receipts |
| S3 Collection | Batch check native receipts, file formats, coordinates and units, image/depth/instance alignment, tick and sensor synchronization, trajectories/states, and evidence and measurement results required by templates; share world states and arrays | Sample various collection types and difficulties; review occlusion/annotation/semantic correspondence issues identified by programmatic checks | Registered observations, measurements and answer sources, source versions, evidence coverage, and missing items |
| S4 Task | Validate canonical instantiation, inspect public prompt fields and answer graphs, reuse S3 measurements and verify bindings, check correct answers and candidates, tolerances, solvability, difficulty, duplicates, template shortcuts, and distribution | Extract representative items by template/generator/scenario type and difficulty; targeted review of free-form expressions with procedural uncertainty and questions regarding evidence necessity | Qualified item shards, scoring rationale, per-item rule results, and tiered review receipts |
| S5 Delivery | Verify closure of S1–S4 receipts, valid versions, final quotas, cross-template/cross-batch duplicates and data leakage, global distribution, and consistency of in-package media/annotations/answers with the official item set; incremental re-review of changed dependencies | Batch representative sampling and re-review of new global anomalies, reusing valid S4 spot-check results | Official dataset, delivery package, per-item acceptance status, global quality and throughput reports |

Initial visual understanding is a necessary production input. When S2 derives per-instance descriptions, relationships, and appearance evidence from reference images, the VLM must fully comprehend task-relevant instances; this saved structured visual analysis is shared across retrieval, reconstruction, and subsequent quality checks. Formal visual quality checks follow the sampling and re-review triggers in the table above. For multi-object frames, batched numerical values, arrays, geometric relationships, or template instances, prioritize parallel checks within a single program call.

### 3.2 Shared Check Rules and Formal Receipts

Reuse existing S1–S5 runners, stage reviews, SceneProgram, native collection receipts, database production status, template admission, and scoring entry points. Implement the following unified behaviors on top of them.

- **Rules have responsible stages.** Each rule registers an ID, checker version, applicable inputs, earliest executable stage, dependencies, criteria, and result fields. Execute each rule only once for the same set of immutable dependencies. S3 computes world-coordinate relationships and item measurements once; S4 verifies the source and prompt binding of these computations; S5 batch-validates related receipts and overall statistics.
- **Separate artifact quality receipts from computation caches.** The former records object/scene/view/item IDs and revisions, input dependencies, rule/scorer/generator versions, actual execution parameters, coverage, measured values and units, thresholds, pass/fail/pending status, reasons, sources, and duration. The latter stores reusable computations such as decoded images, spatial indices, BVHs, physics states, projections, and measurements. Only results formally registered and still satisfying access authorization, versioning, and current contracts are adopted.
- **Reuse by version and dependency.** Reuse keys use existing stable version IDs, controlled release records, and necessary semantic configurations, including actual algorithm/format/checker versions. Leverage existing immutable artifacts and version indices to avoid full re-reads of large files for routine state queries or every re-review. If source files are mutable, first freeze versions and verify input consistency via formal registration.
- **Merge in-flight requests for identical inputs.** For retryable jobs or expensive shared computations, reuse the original submission key or in-flight execution within authorized scopes, input versions, and execution specs, publishing the receipt once via the authoritative entry point. Lightweight checks share intermediate results within batches. For timeouts, restarts, or late results, first verify the original task and generation.
- **Define clear result states.** Record procedurally provable passes, explicit defects, missing inputs, and pending semantic judgments separately. Definite defects enter the repair queue for the responsible object/template/view. Models receive only samples and procedural queries; model review results with specific evidence or locatable findings are included in regression checks. Unresolved required evidence and quality issues continue to block formal delivery.
- **Three-round stage reviews reuse completed checks.** The existing three-round 60-second mechanism verifies actual artifacts, plan identity, source versions, domain receipt coverage, and user instructions in each round. Read existing domain results for identical versions; re-verify after dependency changes. Retain the existing explicit user continue entry point. Within the window, schedule only preparation and independent computations allowed by current gates and with satisfied dependencies.

### 3.3 Local Recalculation and Sharded Scheduling

| Change | Scope Requiring Re-execution | Scope Continuing to Reuse |
| --- | --- | --- |
| Object geometry/function version | Object geometry and function rules, instance-related collision/support/occlusion, affected observations and items | Other assets, main layout, and independent branches |
| Material/texture | PBR channels, visible surfaces, lighting, affected RGB, and items dependent on appearance; expand impact scope if transparency/displacement affects visibility or geometry | Valid world geometry, physics, and measurements unrelated to appearance |
| Instance pose/scale | Instance transforms, adjacent constraints, affected views; track affected states during dynamic contact coupling | Original asset geometry/UV/materials and unrelated instances |
| Camera/Resolution/Crop/Lighting Budget | Corresponds to view imaging, projection, visibility, and related checks; updates pixel evidence when geometric layer dimensions change | Valid frozen world, geometry, and camera-independent measurements |
| Dynamic State or Action Sequence | Replays affected time intervals and coupled states from valid simulation checkpoints, then updates dependent observations | Confirmed prefixes, irrelevant static assets, and independent episodes |
| Template/Generator/Scorer/Problem Statement | Affected templates, semantic rules, corresponding problem shards, and global statistics | Unchanged native evidence, other templates, and problems |
| Checker/Criteria/Sampling Strategy | Re-inspects existing artifacts still constrained by new rules, preserving historical receipts; supplements samples for changed sampling strategies | Common intermediate computations and other valid rule receipts |

Calculate the impact scope based on actual dependency records. Include dependencies with propagation effects such as shared lighting, cross-view, cross-state, dynamic interactions, or global statistics; do not use fixed scopes inferred solely from object names. Quality failures, retries, supplementary sampling, and review windows all use the same dependency relationships.

```mermaid
flowchart LR
  A["S1 Frozen Contract"] --> B["Scenario A Production & QC"]
  A --> C["Scenario B Production & QC"]
  A --> D["Scenario C Production & QC"]
  B --> B1["Observation & Measurement Shards"]
  C --> C1["Observation & Measurement Shards"]
  D --> D1["Observation & Measurement Shards"]
  B1 --> B2["Template Instances & QC Shards"]
  C1 --> C2["Template Instances & QC Shards"]
  D1 --> D2["Template Instances & QC Shards"]
  B2 --> E["S5 Global Merge & Acceptance"]
  C2 --> E
  D2 --> E
```

Phase release is based on the formal plan and corresponding receipts. Preparations that can be executed early, computations with satisfied dependencies, and formal production proceed according to their respective authorizations. When shards generate new receipts, they automatically dispatch the next task; phase reviews still uniformly confirm the entire agreed-upon artifact. Avoid letting a delayed scenario block other work that is already ready.

### 3.4 Template Admission and Full Program Checks

Current `delivery_quality.py:248–260,358–392` requires two sets of counterfactual evidence for each problem, and performs independent blind answering and item-by-item ablation audits for challenge problems. Free-text context, wording variations, and option formats in `question_writing.py:309–327` may trigger audits. `template_review.mjs:279–332` launches an independent sub-session for each evidence package. In 219 sessions, actual quality_start/quality_submit counts were 0, and the time cost at the scale of thousands of problems has not been measured. The number of challenge problem audit packages grows with the product of problem count and evidence quantity.

Upon template admission, freeze task semantics, evidence requirements, generators, parameter constraints, answer procedures, scorers, acceptable answer sets/tolerances, difficulty structure, problem statement variants, and checker versions in one go. Prioritize direct references to existing general rule libraries; when new checks are needed, Qwen writes batch check programs via formal task code tools based on actual templates and common defects, validates normal, erroneous, boundary, and typical counterfactual inputs, and then records the checker and test results via the formal registration entry. Incorporate newly discovered common rules into the same rule library for direct invocation in subsequent batches. For new templates or those with substantially changed semantics, execute typical/boundary/degenerate/counterfactual program regressions, validating generators and scorers using independent known results, geometric identities, transformation invariants, or independent reference implementations. Independent model checks examine representative samples for language, image-text consistency, ambiguity, and potential shortcuts. New templates can be continuously added and validated via the same admission mechanism.

Template instance batch checks include the following rule families.

| Check Category | Execution Principle |
| --- | --- |
| Ground Truth and Answers | S3 batch-computes from native data using approved procedures, registering input/computation versions/results. S4 confirms answer binding and scorers, computing only when valid measurements are missing. Numerical values are checked for units, precision, and margins. |
| Selection, Ordering, and Counting | Use formal scorers to check all candidates and acceptable sets; ordering/ties/boundary counts follow explicit template rules to avoid ambiguity and equivalent options. |
| Problem Statement and Response Materials | Template parameters, fields, references, specific objects/markers, and atlas order must match actual public attachments; normative expressions are generated directly by the generator. |
| Images and Geometry | Reuse S2/S3 camera, projection, visibility, depth, instance, and world states to determine observability of task-relevant parts. |
| Interaction and Authenticity | Native actions, states, contacts, ticks, budgets, final states, and corresponding sensor data use real receipts; deterministic replay is used when necessary; identical task conditions within the same episode share results. |
| Control and Evidence Necessity | Perform regression checks on changed/invariant elements per template; instance-level perturbations and evidence deletions that are directly computable are generated and executed in batches; real state changes use legitimate native evidence. Specific doubts difficult to verify programmatically are referred to the model. |
| Leakage and Shortcuts | Batch check for answer position, constant prediction, single-field reliance, language bias, image marker leakage, and cross-partition duplication within templates. S5 performs global statistics across templates and batches. |
| Quantity and Coverage | Continuously register independent layouts, mandatory states, qualified questions, tasks, and difficulty quotas; deduplicate cross-scenario/state questions by formal ID. |

Execute all explicit program checks for instances. Scheduling aggregates inputs by template rules, identical scenarios, observations, and source files, performing batch reads, vectorized measurements, and shared intermediate computations; checks independent across inputs use actual CPU/GPU concurrency quotas, writing itemized results upon completion. Scenario-class rules can also be executed in batch across multiple objects, camera positions, and states. S4 reuses measurements or check receipts only when valid dependencies and checker versions exist. When generation/scoring logic changes, re-verify the affected scope to avoid circularly proving template correctness using self-generated answers.

### 3.5 Stratified Sampling, Anomaly Review, and Quality Closed Loop

The host automatically generates review queues based on formal templates, generators, scenarios, and actual artifacts. Random samples and localized anomalies are recorded separately. Sample by affected templates and risk features, measuring coverage via scenarios, asset/imaging tiers, difficulty, and interaction types to avoid expanding request volume through full-combination stratification. Record candidate sets, random seeds, sample identities, review strategies, and model versions. Cover new versions, rare conditions, dangerous boundaries, and previously observed defect distributions. Use representative random samples to estimate quality levels; targeted samples for boundaries or anomalies are used to identify specific issues.

Sampling size is determined by the number of strata, historical defect rates, and the defect level requiring investigation. For random sampling within the same stratum, to detect at least a proportion p of defects with confidence probability 1−α, the initial sample size can be estimated using n ≥ ceil(log(α)/log(1−p)), capped at the actual quantity in the stratum; use corresponding hypergeometric probabilities for finite populations. This formula is used to determine sampling budgets and expansion conditions; absence of defects in sampling does not prove correctness for every instance. Templates that have passed and have stable distributions can share historical sampling evidence; additional relevant samples are added when new distributions or generator changes are detected. Review budgets and priorities are adjusted according to actual production plans and service capacity. Required pending checks must have clearly retained status. When batch programs detect explicit errors, they directly return rule failures for repair; semantic/visual doubts and items near decision boundaries enter independent model review.

Model review reads actual public materials, corresponding objects, and rule questions; blind answer packages retain independent context and answer isolation; the same frozen review package does not need to be re-initiated. Review receipts associate samples, review questions, actual evidence, and model/prompt versions. Upon discovering programmable common defects, repair the generator or checker, use full-scale program re-checks on affected templates, scenarios, parameters, and tiers, and re-sample the changed scope. Systematic false positives also trigger updates to checkers and affected receipts. Individual doubts are handled based only on their actual dependencies.

Judge question quality based on native evidence and formal scoring rules; independent model responses are used to test solvability and ambiguity. Disagreements in model results are referred to specific evidence and rule review. Program check coverage, sampling scope, real defects, false positives, and unclosed items across all stages enter the S5 formal report. Compare before and after repairs using the same acceptance criteria to ensure quality and reproducibility.

### 3.6 Restore Original Production Design

The following is recovered from two versions of the 'BenchForge S2 Complete Remediation Plan', the 365-theme list, and the agreed-upon hybrid rendering, dynamic scheduling, and on-demand collection schemes. These serve as business inputs for the overall remediation, with actual deployment status determined by item-by-item acceptance.

**Themes and Independent Scenes.** Retain the 365 original names, IDs, and stable theme identities from Places365; register Chinese names, aliases, spatial purposes, structural modules, role assets, derivable states, and task evidence, expanding as needed. Prioritize themes that contribute to current missing tasks/observation conditions and provide independent layouts, balancing existing modules against new asset costs. Link plans, ScenePrograms, formal scene receipts, and datasets via `theme_id → layout_id → state_id → question_id`. Themes may share layouts; layouts are deduplicated globally by structure and lineage; states are bound to baseline layouts, versions, and actions, with retries, camera positions, and frames inheriting corresponding identities. The same layout and derived states reuse the same data partition across tasks/runs; cross-state questions reference all states. Separately track production counts for new layouts, new states on existing layouts, direct reuse, and formal questions. Historical duplicate scenes are merged based on structure and lineage, keeping active references and formal receipts readable; actual deletion requires authorization and reference checks.

**Three S2 Entry Points Share SceneProgram and Acceptance.** Accepted states can be directly bound or used to derive new states based on current plans and evidence needs. For batch expansion, Qwen determines target relationships, objects, and observation constraints; the CPU generates independent spatial skeletons, filtering for support, passability, connectivity, occlusion, and layout differences, assembling with existing modules. The reference image entry is used to recover structure, achieve realistic appearance, and supplement assets. If users provide existing images, constrain their visible layout; for new reference images, guide FLUX editing using fixed cameras and semantic/depth layouts from previews, preserving generation sources and verifying key objects via projection, contours, and relative depth. Frozen assets and committed poses have their own versions; image estimation proposes local revisions verified by the formal solver. Scale changes scale object sizes, positions, supports, and contact relationships via the same coordinate transformation.

**Examine Original Images for Instance-Level Detailed References Before Retrieval.** Reference images include theme appearances, floor plans, calibrated views, uncalibrated images of the same layout, and object close-ups, saving usage, image versions, camera/scale anchors, and object mappings. When the VLM first views reference images, it completes a full-image instance inventory, recording for each assemblable or evidence-affecting object: position, neighboring anchors, same-class distinctions, orientation, size ratios, parts (openings/bases/handles/joints), color/patterns, PBR appearance, support/occlusion, task-decisive attributes, and unknowns; save this record before generating asset queries. Progress fully visible objects and those requiring additional images based on dependencies. SAM3 performs single-upload, multi-instance segmentation with stable object IDs per image; DA3 performs parallel depth estimation, conducting joint recovery only when multi-view overlap is strictly necessary, using scale and structural anchors for verification. Occlusion supplementary images process only corresponding objects, avoiding waiting for the entire TRELLIS layer. Initial VLM visual evidence is reused in subsequent quality checks.

**Continuous Asset Library Expansion.** Recall based on instance-level requirements, filtering immutable versions by category, appearance, contour, size, material, function, support surface, collision body, and joint capability. If geometry is qualified but appearance differs, derive materials; if no suitable version exists for key parts, functions, sizes, or appearances, identify gaps and create new TRELLIS assets, retaining clear reasons for creation. Prioritize real, suitable meshes for ordinary props; parametric structures like building walls, floors, and partitions can be generated directly; simple geometric substitutes for ordinary props require evidence supporting scene requirements. Objects requiring opening/closing or motion use joint assets verified by real actions. Merge in-progress reconstructions within the same authorization scope sharing crop/mask/model version, seed, and specifications; reference GLBs across scenes. Register complete high-quality versions and derived versions separately; execute programmatic checks fully, while visual spot checks and query reviews rely on actual reference images and generator/asset tiers.

**Three independent asset budgets and on-demand acquisition.** Model generation resolution, delivery triangle count, and texture resolution are selected independently. The 1536 cascade and dual 4K PBR are used for key close-ups, thin structures, and original quality baselines; 1024 standard assets, SMD dual 2K candidates, and 512 small projection backgrounds require formal comparison before entering their respective usage scopes. Select validated tiers based on projection requirements for all formal camera positions in the scene, material UV needs, geometry, and motion requirements. Original high-precision versions are retained, with decimation and texture derivatives accepted separately. Default or committed full mesh and dual 4K PBR specifications are frozen with the plan; lower tiers enter formal production based on evidence from task, reference object, and actual finished product quality comparisons. Existing cup experiment records show a reduction from 5.288 million faces to 482,000 faces, and GLB size from 281.2 MB to 131.7 MB, with generation times of 125/133 seconds on two different cards; subsequent same-card tests will measure USD/BVH and finished product quality. Current on-demand acquisition starts with 1024² panoramas, 1536² key views, and 2048² or native local supplementary captures, using visual tokens of the actual input model and minimum key feature criteria. The original plan recorded 242 Qwen three-tier inputs with 1024/2304/4096 visual tokens respectively, to be confirmed by current model entry point measurements. When the same view satisfies multiple templates, unify to effective evidence requirements; supplementary captures only involve missing camera positions and layers. Dynamic tick, RGB, and sensor sampling are configured independently, saving camera intrinsics/extrinsics, crop mappings, timestamps, and state versions.

**Day-card mixed rendering.** PyTorch3D/PBR rasterization and deferred shading serve as the default path with actual support, outputting required G-Buffers using ambient light/probes, material channels, contact shadows, SSAO, and applicable SSR. When key reflections, shadows, or lighting phenomena require native software ray tracing, it is provided via sparse rays and quality-validated budgets, selected based on actual CoreX capabilities and task requirements. Avoid default high-sample full-screen path tracing. Preserve real PBR channels, UVs, normals, roughness, and metallic variations; check transparent edges, color spaces, and material mappings; repair or rebuild if channels are missing or realism is inadequate. Dynamic sequences check for consistent lighting and temporal flickering. The old 32/64/128 spp comparisons belong to the actual path tracing branch; the original 2048²/1024 samples/32 bounces and related high-precision assets serve as historical quality references; current raster/mixed algorithms are timed according to their real implementation and qualified quality. Output native geometry, state, and actual sensor evidence; real IMU, joints, and robot motion are acquired according to adapted capabilities and task contracts; deterministic derivations have real sources and derivation versions. CPU PhysX handles tasks requiring real dynamics; static relationships are batch-checked by geometric programs. Prioritize resident context, asynchronous physics/rendering/encoding/disk writing, and shared frozen scenes; CoreX-allowed computation graphs and same-card concurrent combinations are used after actual stability stress testing.

**Artifacts and User Interface.** Original diffusion reference images, asset references, and matching/new creation basis, real scene versions, and actual budgets are provided for DSH traceability. Scenes, assets, and evidence are persisted with sufficient sharing; downstream directly reads immutable GLB/full PBR, with old JSON compatibility on demand; USD layering meets upload limits and supports resumable uploads, with acquisition arrays persisted using lossless Zstd. The task tree and report timeline display the same real production state, statistics by topic/layout/status/question, highlighting specific missing items, real deliveries, single image independent viewing, S3 time linkage, native/derived distinction, S4 true answer atlases with related images, answer derivation programs, and S5 formal artifacts.

### 3.7 Implementation Boundaries and Reusable Foundations

Work along existing actual repositories and deployment entry points; Qwen normally uses BenchForge tools for production, with code providing orchestration, checkers, caching, and automatic recovery capabilities. Deployment covers 242/243, using original sessions and formal IDs for continuation, reducing in-flight interference. Existing replay_cache, question offsets, template admission, native receipts, frozen scenes, asset reuse, shared disk transmission, background observation, and stage reviews serve as implementation foundations. Interface/state/schema modifications maintain compatibility with historical data through real call chains; quality and permissions use formal control paths in the code.

### 3.8 Supplement Independent Instances by Template, Share Acquisition, Accept by Question Group

This section incorporates P0-02/03/06, P1-01/02 and P2-01/02. It uses the S1 quotas, S3 native capture receipts, S4 production shards and S5 publication workflow. The change takes effect when a new plan is frozen. Check approved plans against their original contracts and resume existing jobs under their original IDs. See [the original 1,000-item batch](BenchForge-1000-Item-Batch-Shortfalls.md) for the official evidence shortfall and available material.

| Phase | Execution Contract | Batch Checks and Release |
| --- | --- | --- |
| S1 Planning | Freeze qualified question count, independent layout and minimum instance count, per-instance question cap, critical condition quotas, evidence specifications, and question group recipes according to the template version. Evidence specifications separately declare candidate-visible inputs and the camera positions, channels, time windows, calibration, native states, and interaction receipts required for answer recomputation. Template selection determines question construction variables and independence criteria. | Program checks compatibility between quotas, template versions, native capabilities, and available answer programs, identifying conditions with supply deficits. Challenge question freezes must use reasoning, evidence, and testable omitted-step misconceptions. Model reviews new templates and difficult semantic judgments. |
| S2 Scenarios | Qwen selects existing accepted layouts, derives valid states, or designs new layouts based on missing conditions. Scenario receipts record layout, state, and version within the same lineage. | Batch acceptance follows geometric, physical, material, exposure, critical target visibility, and real asset requirements. Only objects, relationships, or camera positions affected by changes are rechecked. Visual spot checks focus on new assets, boundaries, and questionable scenarios. |
| S3 Collection | Prioritize matching existing formal evidence. Check deficits by template version, conditions, and instances, merging compatible missing items into existing collection requests and checkpoints. One receipt can be subscribed to multiple question groups. Only missing camera positions, channels, time windows, or actions are supplemented. | Batch validate collection sources, time, coordinates, and public evidence against frozen specifications. Independent shards proceed to S4 preparation once complete. Program reports question slots fillable with available evidence, instances actually requiring new collection, missing conditions, and blocked question groups. Model only reviews anomalies that cannot be qualitatively determined by the program. |
| S4 Questions | Questions link native receipts, public materials, object relationships or events actually used by answer programs, and question groups and benchmark instances. Generated according to template recipes for standard, difficulty ladder, answer flip, or equivalent control. | Batch recompute ground truth, check public answerability, duplicates, independent instances, and same-source caps for each question. Internal question group review checks if answers change with interventions, if equivalent variants maintain answers, and if unique solutions are lost when critical evidence is removed. Difficulty is determined jointly by template structure, actual necessary reasoning, and materials. Model only spot-checks and reviews questionable items. |
| S5 Delivery | Retain official release and workbench receipts, reconciling question count, layout, instances, conditions, same-source contribution, and collection reuse by template and difficulty. Benchmark layouts and their derived states, trajectories, and control questions enter the same partition. | Reuse valid S1–S4 receipts, batch check cross-shard duplicates, quotas, partitions, and package integrity. Mark stages to return to based on missing question faces, missing necessary observations, or missing new states/layouts. Retain accepted shards, re-verifying only the scope affected by changes. |

**Independent instances are identified by task semantics.** Static questions count independent layouts and valid spatial states separately. Changing camera positions within the same layout can increase observational evidence, but the layout quota still counts as one. Trajectory questions identify instances based on route structure, motion phases, and events affecting answers; cropping time windows, rerunning, or resampling the same trajectory retains the source. Closed-loop questions identify instances based on valid initial states, distinguishable conditions, and required decisions; repeated policy runs can increase receipts. Questions are classified as duplicates if they only change wording, numbering, or use similar windows while retaining the same key facts and reasoning. Delivered item count and independent instance count for question groups are tallied separately.

**Collection sharing is based on the compatibility of formal requests.** Static alignment scenarios revise camera intrinsic/extrinsic parameters, channels, resolution, and valid collection parameters. Motion and closed-loop scenarios further align initial states, carriers, sensors, step sizes, events, and actions. Richer evidence can cover smaller requirements only if it meets original coordinate, time, calibration, and valid quality requirements. The program reuses certified materials and in-flight requests within workspace permissions and original job boundaries. Scheduling prioritizes completing nearly finished question groups, reserving opportunities for scarce conditions, interactions, and motion tasks based on historical throughput. Failures only affect question groups subscribed to that request; others continue.

**Implementation and acceptance are registered by evidence.** The current working tree already includes quota parsing, S3 evidence matching, template sharding, S4/S5 same-source reconciliation, and native trajectory checkpoint reuse. Candidate match omissions, compatible merging of static and dynamic collection specifications, cross-shard reuse of question groups, task-specific independence, and receipt fields need to be verified separately. Execute read-only matching using accepted materials to count reusable question slots and actual new collection gaps. Regression coverage includes the same static receipt being consumed by multiple templates, independent execution of different sensing/action specifications, same-source exceeding limits, scarce condition quotas, complete shards entering S4 first, and partial recovery of missing items. Read-only acceptance of the original batch already has formal receipts; new quotas and new question group rules are verified with new plans.

## 4. P0 Production Blockers and Reliability Issues

### P0-01 DSH Auto-Continuation Idle Loop Leading to Failure

**Audit Evidence.** **DSH auto-continuation idle loop. Confirmed.** 11 occurrences, 5 sessions, d0201d16 alone 4 times. Failed after eight continuations within 4 minutes 36 seconds in round 15. `lifecycle.mjs` treats S2 `needs_evidence` as immediately advanceable; the progress key lacks formal receipts for sub-scenarios and queue changes.

**Scope and Source Code.** S1–S5 host lifecycle and receipt projection. `src/dsh/production/lifecycle.mjs` (stopping), `src/dsh/host/session_operations.mjs` (refill).

**Remediation Mechanism.** Separately store executable, waiting for GPU/subtasks/review, pending input, blocked, terminal, and delivered states for runs/shards. Utilize existing dispatch, continuation, and receipt entry points to calculate the next action using persistent event cursors and original owners; register state commits and pending notification events in the same transaction. Refresh observation time only for identical business progress or duplicate events. Provide `task_id`, `owner`, and recovery conditions for specific missing items. Qwen continues upon receiving valid pending tasks.

**Reuse and Recovery.** Deduplicate receipts by task, revision, generation, and progress events; restart recovery budget only for new valid actions. Reuse current snapshots for idle rounds and status queries. Resend original events on notification failure; save user cancellations and host unloads separately.

**Acceptance Criteria.** Reproduce using d0201 round 15 log replay and actual 19/20 scenario waits; ensure no duplicate wake-ups or eight failures while subtasks are running, and one valid continuation upon arrival of the last receipt. Verify duplicate, late, reload, and cancellation events; zero rebuilds for originally accepted scenarios.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-02 S3 Raw Collection and Per-Question Evidence Contract Mismatch

**Audit Evidence.** **S3 contract linkage. Confirmed.** Latest formal S2 20/20; 62 raw collection records have correct identities but lack per-question `provenance`/`template_id`, resulting in all being rejected. Errors are attributed to scenario identity.

**Scope and Source Code.** S1 evidence contract, S2 receipts, S3 collection registration, and measurement. `src/pipelines/benchmark/execution/production_stages.py` (`validate_collection`), `src/capabilities/scene_library/observations.py`.

**Remediation Mechanism.** First identify the schema, then separately validate raw collection records and per-question measurement records; register stable `capture_id`/`episode`/`frame`, scene revision, camera, sensing, and source versions; template contracts declare required observation fields, units, coordinates, frequencies, and measurement functions. Reuse existing collection index diagnostics and registered programs to automatically generate `provenance`, `template_id`, parameters, answer selectors, and program execution records from registered data; mark missing native fields, templates, and supplementary collection actions; enter S3 through the same formal interface.

**Reuse and Recovery.** Reuse original references and computations for validly registered RGB-D, instances, and states; share arrays, transforms, and projections across templates. New templates generate only corresponding measurements; fixing invalid records modifies only that shard. Maintain compatibility and source retention for both historical schemas; diagnose missing fields and out-of-bounds scenarios separately.

**Acceptance Criteria.** Perform registration regression using the original 62 records; ensure 62/62 original scenario identities are correctly identified; return accurate issues for missing per-question fields. Spot-check computed answers and sources; ensure final formal admission quotas are correct and existing valid frames are not re-collected.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-03 Generator Handoff Lacks Version Merging

**Audit Evidence.** **Sub-session generator handoff is unstable. Confirmed.** 478 historical questions cannot be directly reconstructed; switching family copies yields 328/364/328 records; parent session contains multiple duplicate directories.

**Scope and Source Code.** S1 template admission, S4 sharded generation, handoff. `src/dsh/host/subagent_handoff.mjs`, `src/dsh/workbench/sessions/synthesis.mjs`, `src/capabilities/task_catalog/template_admission.py`.

**Remediation Mechanism.** Establish a generator inventory based on existing template registration and sub-session handoff capabilities. Bind each template to semantics, code entry points, dependency versions, generators/checkers/scorers, inputs, output shards, and formal version numbers. Sub-sessions publish immutable shards individually; parent sessions atomically merge based on template identity and planned quotas. Overlapping candidates are resolved using admitted versions and actual check results, returning conflicts and ownership.

**Reuse and Recovery.** Reuse results for retries with the same template, generator, evidence version, and seed; modifications create new versions for the corresponding template and repair affected question shards. Preserve old versions and traceable dependencies; recover pending shards upon handoff interruption without overwriting other families.

**Acceptance Criteria.** Re-verify template mappings from existing formally readable sources such as families/recovered; validate that full builds reproducibly cover the question set. When revising a single template, other shard files and acceptance results remain valid; exception recovery results in no duplicate questions and no loss of passed templates.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-04 Permanent Queuing Path After Card Swapping

**Audit Evidence.** **Permanent queuing after card swapping. Source code risk.** `fleet_queue.py` adds failed executors to the job exclusion set; jobs may remain queued even after all candidates are exhausted; isolated workers lack complete automatic re-admission.

**Scope and Source Code.** S2/S3 Isaac fleet and native jobs. `third_party/IsaacSim4A100/tianshu/fleet_queue.py`, `capture_checkpoints.py`.

**Remediation Mechanism.** Separate original jobs, attempts, and physical executor leases. Map disconnections, lack of progress, and execution errors to structured reasons; enter recoverable blocked state when candidates are exhausted, triggering reallocation upon health events. Record total execution budget and phase progress time; determine detection and retry logic based on measured long-tail behavior and actual GPU work progress; use lease generations to prevent expired workers from submitting results.

**Reuse and Recovery.** Reuse submitted complete views and valid tiles when the frozen scene, seed/sampling, actual rendering parameters, view layer, and checkpoints are consistent; locally recompute expired or incomplete results. After recovering a failed card, verify with real lightweight requests, perform limited retries, and record isolation reasons.

**Acceptance Criteria.** Simulate observation interruptions, rendering card hangs, and recovery after all candidates become unavailable. Ensure original IDs are successfully delivered, completed valid views are not re-rendered, late-arriving results do not overwrite finished products, and the workbench displays clear phases and recovery conditions.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-05 Inconsistency in Physical GPU Identity, Leases, and Health

**Audit Evidence.** **Inconsistency between real GPU identity and readiness statistics. Confirmed.** Audit sampling found 6 actual hybrid executors, but the summary listed only 4. GPU12 on node 242 is isolated and has no renderer yet is marked ready; two migrated actual GPUs are not correctly counted.

**Scope and Source Code.** 242/243 GPU health and leases. `src/server/deploy/isaac_fleet.py`, `corex_telemetry.py`, `corex_capacity.py`.

**Remediation Mechanism.** Maintain devices, contexts, workers, models, capabilities, and lease generations by physical PCI/UUID, with logical routing managed separately. The 'ready' state is determined by actual GPU ownership, process executability, VRAM, and isolation status; stop new allocations for anomalous cards and perform limited re-verification based on real requests.

**Reuse and Recovery.** Schedulers, observers, and dashboards share valid version snapshots; during migration, original job routing is preserved while actual executor identities are atomically updated with the lease. Runtime probes must not clear healthy leases; shared cards use measured concurrency combinations.

**Acceptance Criteria.** Real requests and receipts for all 32 cards match physical capacity and scheduling reports; reproduce migrations such as registering GPU4 as actual 10, ensuring no missing or duplicate counts, and clearly defining states for renderer/isolated cards.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-06 Full-Stage Quality System and Model Audit Scalability

**Audit Evidence.** **S5 Audit System Scalability and Scheduling Gaps. Source Code Confirmed.** No `quality_start`/`quality_submit` observed in the 219 audited sessions. The existing formal S5 entry still requires `changed`/`invariant` controls for every question and full item-by-item blind audits for challenge questions. This overhead lacks empirical testing at the scale of thousands of questions.

**Scope and Source Code.** S1–S5 full-stage quality scheduling. `src/capabilities/evaluation/benchmark/delivery_quality.py` (`check_item`/`audit_delivery`), `src/capabilities/dataset_authoring/question_writing.py`, `src/dsh/tools/benchmark/template_review.mjs`, `src/pipelines/benchmark/execution/review_checks.py`.

**Remediation Mechanism.** Implement template admission, programmatic rule registration, sharded full checks, model stratified sampling, and anomaly review as per Section 3. Refactor the default S5 contract of two counterfactuals per question and item-by-item model blind audits for challenge questions into template-level regression plus executable batch instance checks, arranging supplementary native controls based on real needs; handle model processing via sampling and pending issues. The host automatically schedules dependencies, publishes receipts, and advances the original stage.

**Reuse and Recovery.** Cache based on formal artifacts, rules, dependencies, and model/prompt/sampling versions; after fixing generators, re-verify only affected scopes. S5 aggregates S1–S4 receipts and new global rules. Sampled items retain independence and actual evidence.

**Acceptance Criteria.** When producing full questions from admitted templates, coverage of applicable programmatic rules is verifiable for each item; model request volume grows according to sampling and anomalies. Real or explicitly constructed defects such as incorrect GT, duplicates, wrong images, answer leakage, ambiguity, thin components, and boundary issues are locatable; compare against quality, time, sampling, and regression reports.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P0-07 Deployment Artifacts and Source Code Version Discrepancy

**Audit Evidence.** **Runtime Version and Source Code Discrepancy. Confirmed.** During the audit, the profile loaded `session-operations-retained-watch-v1.mjs` from 11:22 UTC, while the host source code was still changing at 13:27, and the running entry still contained eight finalization exceptions.

**Scope and Source Code.** Deployment, schema, model weights, and actual entry points. `src/dsh/build.mjs`, `local_bundles.py`, `src/server/deploy/`, and the current profile.

**Remediation Mechanism.** Unify existing source code builds and rolling deployments; register source checkout/build IDs, submodule versions, schema/capability/model, and validator versions, reporting via actual loaded identifiers of running components. Compatibility of frontend hosts, tools, observers, gateways, backends, and workers is checked programmatically. New tasks select compatible releases, while old tasks retain frozen specifications and legacy receipt reading methods, with component-by-component drain switching and failure rollback.

**Reuse and Recovery.** Generated bundles are updated by existing entry points; version registration uses build manifests instead of repeated full-repo scans. Old jobs pin their required capability versions, and historical data is accessed via formal compatibility readers; completed artifacts can be reused under compatibility contracts.

**Acceptance Criteria.** Intentionally retaining old bundles is detected during deployment acceptance; actual tools, schemas, models, and real request receipts for 242/243 are consistent. Verify that original sessions/jobs continue, old artifacts remain visible, original URLs/tokens are available, and publication failures allow partial recovery.

Implementation Status: Pending implementation and acceptance; this is design refinement.

## 5. P1 Major Throughput Losses

### P1-01 Global Stage Barrier

**Audit Evidence.** **Global stage barrier. Source code confirmed.** Formal S3 is only allowed after full S2 scenario completion; S4 depends on full S3, and S5 depends on S4. Partial S3 pre-checks are supported, but a continuous pipeline from scenario to question sharding has not been established.

**Scope and Source Code.** S1–S5 dependency scheduling, themes, and scenarios. `src/pipelines/benchmark/design/production_steps.py`, `src/pipelines/benchmark/execution/runner.py`.

**Remediation Mechanism.** Express formal plan themes/layouts/states, observations, measurements, template shards, and review shards as an internal task dependency graph, reusing the runner's allocation and stage receipts. S2 acceptance events trigger S3 preparation and collection for authorized branches; once S3 dependencies are met, S4 candidate/formal shards are formed, and stable S4 artifacts enter programmatic quality checks and independent sampling. Formal merging at each stage follows existing contracts; cross-view/cross-state tasks wait for their own dependencies.

**Reuse and Recovery.** Reuse scenario-level/template-level checkpoints and in-flight tasks; independent branches complete based on their respective conditions, and local fixes only invalidate descendant dependencies. Complete permitted preparatory work during user review periods and track versions.

**Acceptance Criteria.** When one room is rejected or waiting, other qualified branches show actual receipt-based progress; cross-scenario question sources are complete. Verify quotas, real quality chains, and recalculation counts stage by stage, and compare end-to-end critical path times.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-02 Stage Review Waiting and Redundant Checks

**Audit Evidence.** **Review window consumes budget. Confirmed.** Three rounds of 60 seconds each for S1–S5. A real full session takes 182/182/181/181/181 seconds for the five stages, totaling 907 seconds.

**Scope and Source Code.** S1–S5 review timing and actual quality checks. `src/storage/review_progress.py`, `src/pipelines/benchmark/execution/review_checks.py`.

**Remediation Mechanism.** Continue using the current three-round automatic stage reviews, user edits, and explicit early continuations. Stage timers read formal check coverage and valid receipts, verifying user instructions and artifact versions; real defects are handled by corresponding domain program checkers. Overlap authorized independent preparation, resource warming, shard computation, and sampling with the review window.

**Reuse and Recovery.** Three rounds of checks for the same plan and artifacts reuse domain results; only corresponding rules are re-verified when dependencies change. Soft fixes retain original review conditions, while hard requirement changes are handled according to user-approved contracts.

**Acceptance Criteria.** Reproduce the 907-second baseline for five stages, reporting user review waiting time, actual check time, and overlappable computation time item by item; zero redundant domain recalculations for the same version, meeting formal release conditions with realistic timing. If it still exceeds 20 minutes, report the critical path factually.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-03 Excessive Context Compression Time

**Audit Evidence.** **Context compression too slow. Confirmed.** 398 starts, 397 ends, cumulative 32,230 seconds; median 209 seconds and P95 435 seconds for the recent 80 instances. d0201 accumulated 23 minutes 53 seconds, successfully compressing inputs of 139k–167k.

**Scope and Source Code.** Qwen context and DSH. `third_party/deepseek-harness4BenchForge/packages/compaction/compaction-basic/src/index.ts` and the summary module in the same package.

**Remediation Mechanism.** Save structured execution checkpoints for each production session: tasks, constraints, frozen versions, actual artifacts, quality receipts, blockers, pending actions, and event cursors. Tools return summaries and query entry points by default; long JSON, long traces, and images are paginated on demand; initial visual analysis and sampling evidence are reused by version. Independent compression has clear progress, duration, and failure degradation, with recovery based on business state.

**Reuse and Recovery.** Reference the same plan and atomic receipts during compression and reload; native results, tool outputs, and images with unchanged versions are not repeatedly injected into the model context. Summaries only organize saved facts, while business identities and user requirements come directly from formal records.

**Acceptance Criteria.** Reproduce long sessions with compression/interruption, continuing the original run and actions without redoing completed stages. Record input tokens, visual tokens, duplicate injection volume, compression P50/P95, and formal delivery time for each step.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-04 Synchronous Waits and Independent Branch Stalls

**Audit Evidence.** **Synchronous wait delays. Confirmed.** In the recent 42 sessions, `wait_agent` occurred 90 times totaling 6 hours 34 minutes, `benchforge_wait` occurred 288 times totaling 92 minutes 57 seconds, and 4 long `ask_user` events totaled 7 hours 30 minutes. Cross-session cumulative time may overlap.

**Scope and Source Code.** Original sessions, sub-sessions, remote tasks, and user reviews. `src/dsh/host/session_operations.mjs`, `src/dsh/production/lifecycle.mjs`, `src/dsh/tools/scene/capture/continuation.mjs`.

**Remediation Mechanism.** Integrate `wait_agent`, `benchforge_wait`, remote model states, and user reviews into the dependency events of P0-01. Persist objects, targets, and recovery conditions before waiting; automatically notify dependents upon subtask completion. The model can continue executable branches within the original task; necessary user decisions only block associated branches.

**Reuse and Recovery.** Use the last trusted snapshot for repeated state reads; background runs, preparations, and formal reviews subscribe to the same wait event only once. Late asynchronous receipts are handled according to the original owner, task generation, and authorization.

**Acceptance Criteria.** For original sessions, track synchronous wait counts, idle model rounds, effective subtask concurrency, and latency from receipt to executable action. Ensure correct continuation under combinations of user input and late results.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-05 Production Recovery After Host Reload

**Audit Evidence.** **Incomplete host reload recovery. Confirmed.** 48 `disposed` events across the repository; 13 rounds of concentrated aborts occurred at 13:14 UTC on 12/19, with one round having previously run for 7 hours 51 minutes.

**Scope and Source Code.** DSH hot reload and service recovery. `src/dsh/production/projection.mjs`, `lifecycle.mjs`, `src/dsh/host/session_operations.mjs`.

**Remediation Mechanism.** Separate host lifecycle from persistent production tasks. Save original owner/run, job IDs, leases, commit keys, pending events, checkpoints, and review deadlines. After reload startup, restore observation and dispatch from formal state, first reconciling executed commits/publishes. Separate cancellation state from service `disposed` state.

**Reuse and Recovery.** Reloads do not clear valid business receipts or in-flight tasks, preserving legacy read methods. Lost notifications are re-delivered; duplicate commits recover via original idempotency results; terminal states are committed only according to the valid version.

**Acceptance Criteria.** Test unload recovery at boundaries for commit, capture, publish, QC, and notification; ensure actual original job states and artifacts remain consistent. No double commits, double deliveries, or false wake-ups from old messages; recovery time is included in reports.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-06 Full USD Recompilation Due to Local Changes

**Audit Evidence.** **Full USD recompilation for local changes. Confirmed.** Two campus scene versions changed only one mesh out of 25 and one camera position; cold compilation took 66.3 seconds and 151.2 seconds respectively; each version generated ~482 MB USD and 212 MB vertex cache.

**Scope and Source Code.** S2 USD compilation, S3 frozen scenes. `src/capabilities/isaac_sim/compile_worker.py`, `asset_bundle.py`, `compiled_upload.py`.

**Remediation Mechanism.** Compile composable layers based on differences in asset geometry/UV, materials, instance transforms, structure, cameras, and states; bind thin scene layers to object layers; reuse original mesh layers and chunked upload implementations. During composition, batch validate reference closure, coordinates, PBR, and full meshes. Proactively split layers according to existing upload limits; persist layer states and upload receipts.

**Reuse and Recovery.** Cache keys comprise asset version, compilation/format, channel, and structural configuration; camera-only changes update the camera layer, while object-only changes update relevant layers and collision/scene dependencies. Concurrent object compilations with identical keys are merged, and upload failures resume from incomplete chunks.

**Acceptance Criteria.** Compare against cold compilation baselines of 66.3/151.2 seconds for the original large scene; ensure zero recompilation of unrelated objects when modifying a single object or camera position. Verify topology/UV/PBR/transforms, layer closure, consistency with final artifacts, and end-to-end import time; record output volume and chunked recovery.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-07 Hybrid Rendering Geometry and BVH Cold Loading

**Audit Evidence.** **Hybrid rendering geometry and BVH cold access. Confirmed.** For the same ~482 MB frozen scene, cold load took 139.96 seconds (geometry: 82.10s, BVH: 28.40s), while hot load took 41.02 seconds. Cold access shading and readback took 20.64 seconds, hot took 32.86 seconds; geometry and BVH account for approximately 79% of cold wall-clock time.

**Scope and Source Code.** S2/S3 native hybrid rendering and scheduling. `third_party/IsaacSim4A100/tianshu/worker.py`, `camera.py`.

**Remediation Mechanism.** Maintain a persistent context cache for geometry, materials, BVH, and scene snapshots; prioritize batching camera positions from the same snapshot, allocating based on cold/hot costs and available CPU RAM/VRAM. Distinguish between object BVH, scene instance acceleration structures, and view shading; update instance BVH while reusing object layers where applicable.

**Reuse and Recovery.** Reuse corresponding caches only when frozen asset/geometry/transform/renderer versions match; reuse geometry based on dependencies when materials change, and update affected structures when dynamic meshes change. Caching is constrained by actual resource pressure and fairness; migration executes along original view checkpoints.

**Acceptance Criteria.** Use the same 482 MB scene with cold 139.96s and hot 41.02s as baselines; separately report import, GPU upload, geometry/BVH, shading, readback, encoding, and cache hits; verify image/ground-truth quality for all camera positions and multi-scene P95.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-08 Redundant Three.js Re-rendering After Native Completion

**Audit Evidence.** **Redundant Three.js rendering after native capture. Confirmed.** The six native views for batch sf_b286 completed at 12:39:47 UTC, followed by over two minutes of separate re-rendering.

**Scope and Source Code.** S2/S3 imaging backend and quality. `src/capabilities/isaac_sim/capture_stage.py`, `evidence.py`, `src/capabilities/threejs/capture.py`.

**Remediation Mechanism.** Freeze the formal observation plan for each camera position; proceed directly to programmatic acceptance when native RGB and ground truth meet task conditions. Delegate only views strictly requiring browser rendering to the Three.js batch, reusing browser processes and loaded assets. Apply corresponding alignment rules for camera positions requiring cross-backend matching. Localize failures to browser loading, color/material, or geometric deviations, and perform local re-verification by object and view.

**Reuse and Recovery.** Reuse based on scene/camera/actual backend/state/material/output specification and validation version. Preserve independent sources for evidence where native/Three.js outputs are not interchangeable; re-execute only the corresponding views when re-rendering is strictly necessary.

**Acceptance Criteria.** Verify native receipts and publication order in the original six-camera scene; ensure no additional re-rendering occurs when qualified RGB/ground truth already exists. Views requiring additional backends must meet applicable alignment criteria such as the original 2% threshold; verify large GLB Range, exception fallbacks, and program/model quality results.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-09 Long Tail in Physics, Support, and Intersection Validation

**Audit Evidence.** **Long tail in geometry/physics validation. Confirmed stage durations.** For the large scene: settle 58.7s, exposure pre-check 53.2s, USDZ export 42.9s, and export-to-close took 347s once. The durations for individual support/intersection operators in this segment were not broken down.

**Scope and Source Code.** S2/S3 geometric and physical quality. `src/capabilities/isaac_sim/capture_stage.py`, `native_geometry.py`, `native_intersections.py`, `exposure_preflight.py`.

**Remediation Mechanism.** Itemized logging for USD opening, mesh unwrapping, support surfaces, broad/narrow phase intersection, traversability, settling, and exposure. Shared spatial indices, native geometry, and support hierarchies enable programmatic batch filtering of candidate relationships. Real CPU PhysX is executed only when necessary for tipping, sliding, collisions, robot motion, and joint responses. Low-cost exposure/visibility pre-checks are completed before expensive imaging.

**Reuse and Recovery.** Object geometry, poses, physical parameters, contact objects, and scene state versions determine receipt reuse. Local modifications trigger re-testing of relevant relationships, while dynamic propagation replays based on actual contact dependencies. Camera changes only affect view evidence.

**Acceptance Criteria.** Itemized timing for large scenes: settle 58.7s, exposure 53.2s, export 42.9s, and a 347s long tail. Validate stable contact, size scaling, clearance, and non-degradation of local repairs using real desktop cups/trophies, indoor/outdoor traversal, and joint states.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-10 Actual Rendering Parameters Inconsistent with Requirements

**Audit Evidence.** **Actual rendering mode and requested budget are inconsistent. Confirmed.** Hybrid mode for 2048/1024 requests actually used spp1/bounces0; real 1024 spp/32 bounces for three cameras took 10199.96 seconds, whereas explicit hybrid mode for three cameras took approximately 52–98 seconds.

**Scope and Source Code.** S1 observation contract, S2/S3 rendering selection. `src/capabilities/isaac_sim/view_resolution.py`, `view_execution.py`, `capture_contract.py`, `third_party/IsaacSim4A100/tianshu/worker.py`, and `camera.py`.

**Remediation Mechanism.** Determine panoramic/key/local pixel tiers based on minimum visible task features and measured VLM input budgets. Specify RGB, native geometry layers, and temporal sensing separately. The gateway selects PyTorch3D/PBR hybrid or actual native paths requiring ray tracing based on capabilities and accepted quality tiers. Programmatic checks verify exposure, color, geometric annotations, and view coverage; new tiers undergo spot checks on representative scenes, with local upgrades for uncertain views.

**Reuse and Recovery.** Requests and actual render_mode, resolution, sampling, bounces, exposure, denoise, camera, state, seed, and evidence layers are included in the frozen receipt. Real-world measurements are shared; changing the budget for RGB at the same camera position only updates affected image/pixel mappings. Applicable 32/64/128 sample comparisons and high-quality baselines are recorded separately.

**Acceptance Criteria.** Compare quality, ground truth alignment, and throughput for the same image, camera position, and seed; verify actual mode and parameters. Test task discriminability for 1024², 1536², 2048², and local supplementary captures on typical/difficult boundary views. Report actual specifications separately for path tracing and hybrid samples; any tier must meet formal task requirements. When the program determines specific objects lack evidence, it should only increase the budget for the corresponding view, asset, or evidence layer, avoiding full-scene upgrades.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-11 SMD Distillation and CoreX Attention Adaptation

**Audit Evidence.** **SMD has not become an actually schedulable production capability. Confirmed (at audit time).** Online 11 orderable routes had smd_adapter_ready=false and empty manifests; the actual two instances were native 1024, 12/12/12 steps, dual 4K. The two-machine route defaulted to native1024_direct, dual 2048, with the default shape provider as Hunyuan3D2 Turbo; the formal first-build review explicitly selected trellis2_native, with two real jobs running on 243 GPU12 and 242 GPU0 respectively, with a queue time of approximately 2ms.

**Scope and Source Code.** S2 TRELLIS model capabilities and stable operation. `src/capabilities/asset_generation/generation_stage.py`, `trellis_profiles.py`, `third_party/FastTrellis2/fasttrellis2/runtime/corex_attention.py`.

**Remediation Mechanism.** Restore CoreX adaptation, actual loading, and schedulable profiles for the two SMD LoRAs. Model interfaces expose actual model, LoRA, sampling, shape/texture tiers, and attention implementations, recording flash/SDPA/FP32 branches for sparse/dense modes and stage timings; locate slow/abnormal operators under real requests. Determine tiers for normal/critical objects according to Section 3 requirements.

**Reuse and Recovery.** Reference image cropping, masks, model/LoRA, seed, and sampling/geometry/texture specifications serve as the basis for in-flight merging and immutable assets. Weight or sampler changes create new versions, reusing originally accepted assets; card failures are safely recovered along the original provider ID.

**Acceptance Criteria.** Conduct real-world tests on 242 healthy cards comparing SMD 1024 + dual 2K against the original 1536 + dual 4K, using fixed reference images, seeds, and camera positions; verify actual LoRA receipts, shape/critical components/PBR, stability, duration, P95, and qualified asset/scene throughput. Continuous operation checks trigger paths for historical anomalies such as slow FP32 and SIGTRAP.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-12 TRELLIS Post-processing and Registration Long Tail

**Audit Evidence.** **TRELLIS post-processing/registration. Confirmed.** Two instances took 187 seconds; native inference 85.38/69.22 seconds, post-processing 46.78/41.49 seconds, GLB to platform 1.74/1.87 seconds, platform registration 36.05/30.18 seconds. Output 8.1 million/6.76 million triangles, with a decimation target of 16777216.

| Original stage timings (sub-items included in post-processing) | Two assets A/B (seconds) |
| --- | --- |
| BVH | 7.51 / 5.86 |
| CPU xatlas UV | 13.50 / 10.80 |
| GPU texture baking | 4.55 / 3.85 |
| CPU texture hole-filling | 18.07 / 17.60 |
| GLB encoding | 4.86 / 1.49 |
| Worker total duration | 147.93 / 117.12 |

**Scope and Source Code.** S2 asset post-processing/registration, impacting S3 compilation. `src/capabilities/asset_generation/generation.py`, `mesh_export.py`, FastTrellis2 service/UV/post-processing modules, native `object.complete.json`.

**Remediation Mechanism.** Schedule CPU/GPU-dependent tasks separately for inference, geometric decimation, BVH, xatlas, baking, hole-filling, packaging, and platform registration. Safe same-card staggering and asynchronous encoding allow advancing to the next asset during CPU post-processing. Model resolution/polygon count/texture are tiered independently, with programmatic checks for critical interfaces and thin structures; original high-precision versions are retained by asset ID, and GLBs are passed directly downstream.

**Reuse and Recovery.** Share BVH, collision, and texture-related results by geometry/UV version; texture derivatives depend on material and UV. Validate platform registration once and record trusted metadata, reusing existing files or publication references. Retries execute only post-processing steps lacking valid receipts.

**Acceptance Criteria.** Compare wall-clock time and overlap stage-by-stage against real receipts for the original two assets; test the impact of decimation and texture tiers on registration, USD, collection, and final products using three rooms and instances of varying sizes like cups/books. Ensure complete mesh/UV/PBR, critical functionality, and overall quality, while recording actual hardware stability.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-13 32-Card Elastic Scheduling

**Audit Evidence.** **Dynamic scheduling is limited by fixed donors, cooldowns, and global locks. Source code confirmed.** 32-card telemetry is visible; the audit window shows 6 healthy hybrid executors, with 4 CPU lanes per machine; card transfers involve multi-stage serial waiting.

**Scope and Source Code.** All models on 242/243, Isaac, and programmatic quality checks. `src/server/deploy/corex_autoscale.py`, `corex_transfer.py`, `corex_resources.py`, `corex_capacity.py`.

**Remediation Mechanism.** Queue and resource quotas are jointly determined by pending workload, estimated service time, cache temperature, VRAM, CPU/RAM, storage, and network pressure. Long and short tasks are staggered; programmatic quality checks and model sampling run on separate resource pools. Role changes involve per-card locking, draining, atomic leases, and rollback, with independent cards migrating in parallel. Shared cards are enabled based on actual stable concurrency combinations and resource budgets.

**Reuse and Recovery.** Retain resident model weights and scene caches, estimating card borrowing/cold start costs. Set feedback conditions and aging fairness based on measurements to avoid frequent card switching. All data and checkpoints for a single in-flight task are bound to the original lease generation.

**Acceptance Criteria.** Measure 32-card availability, estimated backlog seconds per component, idle reasons, effective working time, card switching/cold starts, queue P95, and qualified deliveries. Include scenarios such as idle cards accepting jobs, single-card failures, CPU/storage pressure, and multi-session parallelism.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P1-14 Capture Observer Serial Polling

**Audit Evidence.** **Capture observer uses high-frequency serial polling. Confirmed by source code.** `retained` launches `server.cli` every 5 seconds with a 30-second cap; the backend creates a new gRPC connection per shard with a default 60-second timeout; a single shard timeout may discard other progress in the current round.

**Scope and Source Code.** Capture observer, gateway, and host. `src/dsh/tools/scene/capture/capture_runtime.mjs`, `continuation.mjs`, `src/capabilities/isaac_sim/capture_receipts.py`, `retained_delivery.py`.

**Remediation Mechanism.** Use existing controlled services to provide a resident observer endpoint, querying by run/job/shard/owner with shared gRPC connections. Limit concurrency for shard observation, handle timeouts individually, and save final trusted progress; emit events only on semantic changes or when action is required. Distinguish between queuing, preparation, rendering, evidence persistence/publication, and quality acceptance.

**Reuse and Recovery.** Normal observation reads existing authoritative state, deduplicates event versions, retains the previous snapshot on failed queries, and restores original job subscriptions upon reload. Read permissions follow the actual owner scope; invalid historical references return structured diagnostics.

**Acceptance Criteria.** Inject an RPC timeout for multi-shard observation; other progress continues normally. Record CLI launch counts, RPC counts, model wake-ups, and receipt latency. The original job is fully published and state is restored without duplicate captures.

Implementation Status: Pending implementation and acceptance; this is design refinement.

## 6. P2 Scalability and Minor Overheads

### P2-01 S3 Re-validates Entire Evidence Set

**Audit Evidence.** S3 performs full re-validation, reading the entire evidence ledger and checking each entry on every run. An in-operation cache already exists.

**Scope and Source Code.** S3 admission, S4/S5 receipt consumption. `src/pipelines/benchmark/execution/production_stages.py`, `src/capabilities/dataset_authoring/replay_cache.py`.

**Remediation Mechanism.** Register check rule coverage, source versions, errors, and quota contributions per capture/measurement shard; share native arrays, spatial indices, and decoding. After incremental validation, a merge process handles cross-shard deduplication, partitioning, and complete quota accounting.

**Reuse and Recovery.** Persistent caches replace in-operation-only caches for repeated validation, reusing evidence and computations across retries for the same version; use dependency invalidation rules when checkers or sources change.

**Acceptance Criteria.** After modifying a small number of records, verify that only relevant rules are executed. Count duplicate JSONL/large file reads and total batch wall-clock time; ensure old qualified evidence remains valid.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-02 S4 Full Batch Rebuild After Partial Failure

**Audit Evidence.** S4 performs batch rebuilds after partial failures, with `produce` looping by template. Common media and shared answer sources have already been deduplicated.

**Scope and Source Code.** S4 generation, S5 batch merging. `src/capabilities/dataset_authoring/production.py` (`produce`), `item_index.py`.

**Remediation Mechanism.** Assign stable item IDs based on template/seed/source and quota; write independent shards and atomic indices, saving generation, programmatic checks, and review results per item. Locate generator/parameter ranges for failed items, repair affected shards, and incrementally update statistics.

**Reuse and Recovery.** Reuse original identities, media, measurement and answer sources, qualified questions, and template receipts; generator version changes only invalidate affected questions; repeated execution of the same shard results in no duplicate publications.

**Acceptance Criteria.** Reproduce single-template fixes from existing question sets, ensuring question counts, attachments, and acceptance receipts for other templates remain consistent; measure recomputed question counts, read/write bytes, and retry latency.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-03 Native Closed-Loop Replay Subprocess Overhead

**Audit Evidence.** Physical/interactive replay launches an isolated CPU PhysX subprocess each time, with a 60-second timeout.

**Scope and Source Code.** S3/S5 native closed-loop. `src/capabilities/dataset_authoring/physx_episodes.py` (native_run), `physx_episode_worker.py`.

**Remediation Mechanism.** Prioritize registered episodes for programmatic batch measurement and necessary replays, separately accounting for subprocess startup and actual execution time. Only validate a controlled persistent pool with resettable isolated contexts if startup overhead becomes a measured bottleneck.

**Reuse and Recovery.** Reuse native trajectories and measurements for identical real snapshots, actions, and physics versions; recover changed episodes from valid checkpoints. Rebuild anomalous processes per lease, preserving original jobs and data.

**Acceptance Criteria.** Verify cold/hot replay outputs against real joint, contact, IMU-related states, and robot trajectories; validate state isolation across different episodes and exception recovery; report startup and execution latencies and P95.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-04 Cross-Workspace Artifact Path Mismatch

**Audit Evidence.** Bare relative paths across workspaces; 38 out of nearly 42 mesh import files were missing.

**Scope and Source Code.** All-stage tools and workspaces. `src/dsh/tools/scene/tools.mjs`, `src/server/task_workspace.py`.

**Remediation Mechanism.** Unify existing controlled artifact references: workspace/owner, artifact_id, revision, purpose, parent task, and standard path. Producers return references; consumers resolve with single authorization; sub-sessions, formal background tasks, and history records maintain compatible semantics.

**Reuse and Recovery.** Cache resolution results for the same version; re-verify upon permission or version changes. When paths are not found, provide valid entry points and missing items to avoid re-executing models due to path guessing.

**Acceptance Criteria.** Replay the 38 failed mesh import paths and original cross-task session reads; correct references allow recovery of the same file, illegal out-of-bounds access is still rejected, and normal relative paths resolve against registered roots.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-05 JSON Pointer and Evidence Selector Errors

**Audit Evidence.** JSON Pointer errors caused nearly 10 evidence read failures plus 2 pre-check failures.

**Scope and Source Code.** S3/S4 evidence selectors/tool reads. `src/dsh/tools/scene/report_view.mjs`.

**Remediation Mechanism.** Provide field catalogs, valid JSON pointers/indices/pagination cursors from existing schemas and actual results; validate types at execution entry points, returning object locations and available fields on error.

**Reuse and Recovery.** Reuse valid fields and indices for the same schema revision; re-query upon source version changes. Maintain original request identities separately for diagnostics, queries, and publications.

**Acceptance Criteria.** Reproduce erroneous pointers to return structured specific locations and recover reads; ensure old evidence remains usable; reduce byte counts for repeated reads of large reports.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-06 SAM3 Stalled Instances

**Audit Evidence.** 242 SAM3 local instances have long-term queue=2, active=4, completed=55, yet remain accepting.

**Scope and Source Code.** S2 SAM3 and model pool. `src/server/deploy/model_pool.py`, `src/capabilities/asset_generation/reference_layout_stage.py`.

**Remediation Mechanism.** Determine true health based on completion counts, queue age, request stages, and small real requests. When stalled, drain traffic and recover incomplete instances based on original requests; multiple instances of the same image share images/features, with DA3 parallel processing from the same source.

**Reuse and Recovery.** Bind completed masks to image version/model/instance ID/segmentation parameters for reuse on retry; only supplement incomplete objects and instances requiring additional images.

**Acceptance Criteria.** Re-examine the 242 instances showing queue2/active4/completed55 to verify traffic draining, re-admission, and non-duplication of completed segmentations; measure throughput on normal SAM3 samples (~0.7s).

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-07 Unbounded Waiting for Model Providers

**Audit Evidence.** Polling for model queued/running states resets timeouts, potentially causing indefinite waits.

**Scope and Source Code.** FLUX/SAM3/DA3/TRELLIS model tasks. `src/service_access/http_tools.py`.

**Remediation Mechanism.** Distinguish between client transmission, queuing, actual execution, publishing, and terminal states; monitor last real progress and reasonable budgets for each stage. Periodic status receipts do not automatically extend the business no-progress budget. On timeout, first check the provider ID; resume tasks from existing outputs during fault recovery.

**Reuse and Recovery.** Directly reuse provider artifacts that are completed and version-compliant; use persistent submission keys to prevent duplicate order creation after timeouts; audit network query retries and execution retries separately.

**Acceptance Criteria.** Simulate continuous queued/running states with no progress and cross-machine network interruptions to ensure root cause identification and safe recovery. Verify no duplicate remote tasks or completed objects, and report actual wait and execution times.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-08 Theme and Asset Retrieval Costs

**Audit Evidence.** Asset retrieval checks up to 24 candidates individually for acceptance, with up to 4 serial visual matches; specified IDs may still trigger full-page scans.

**Scope and Source Code.** S1 theme retrieval, S2 asset candidates. `src/storage/shared_assets.py`, `src/capabilities/asset_generation/shared_library.py`, `reconstruction_review.py`.

**Remediation Mechanism.** Use 365 themes and continuously expanding configurations to generate authorized retrieval conditions based on detailed per-instance references. Index categories, geometry/dimensions, appearance, materials, functionality, and availability status. First, use programmatic batch convergence for candidates and acceptance receipts, then use model review for subtle differences in hard-to-identify cases. Save evidence for hits/derivations/new creation gaps.

**Reuse and Recovery.** Reference description versions, query conditions, asset versions, and visibility scope serve as matching criteria; reuse identical valid hits, and refresh negative results when new relevant assets or requirement changes occur. Add new assets to the library via the same registration entry point.

**Acceptance Criteria.** Verify recall/ranking, specific rejection reasons, and final new creation behavior for multiple instances of the same type, different features, assets requiring new creation, and qualified candidates. Measure candidate re-check counts, model review counts, retrieval latency, and sharing rates.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-09 Duplicate Validation in Asset Registration

**Audit Evidence.** Asset registration repeatedly expands full grids, checks materials, and validates dependencies.

**Scope and Source Code.** S2 asset registration and all downstream components. `src/capabilities/asset_generation/generation.py`, `mesh_export.py`, `publication.py`.

**Remediation Mechanism.** The generation side registers a complete manifest including mesh/UV/PBR, dimensions, supports, collisions, and functionality; the platform's controlled entry point performs a single true validation and saves itemized official receipts. Downstream components directly reference GLB files and version metadata. Legacy JSON is read/converted on demand.

**Reuse and Recovery.** Itemized versioning identifies dependencies on geometry, materials, UVs, and physical functionality. Geometry is reused when only materials change; concurrent registrations with the same key are merged, and publications reuse immutable references based on actual permissions; failed repairs only fill in missing items.

**Acceptance Criteria.** When the same asset is used across two or more layouts, unpacking/checking is executed once during registration; full GLB/UV/PBR is readable across machines; legacy formats remain correctly compatible; metrics for registration time, CPU/RAM, and disk writes are collected.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-10 Frequent Synchronous Disk Writes for Rendering Checkpoints

**Audit Evidence.** For 2048-path tile checkpoints, theoretically 128 tiles, 144MiB of intermediate data, and up to 512 fsync calls.

**Scope and Source Code.** Native tile/view checkpoints. `third_party/IsaacSim4A100/tianshu/capture_checkpoints.py`, `camera.cu`.

**Remediation Mechanism.** First, isolate timing for checkpointing, encoding, file, and directory synchronization. Batch commits and publish atomic receipts at valid sampling/tile boundaries; overlap GPU computation with background encoding and disk writes; determine commit granularity based on actual workload, memory, and acceptable loss of uncommitted progress.

**Reuse and Recovery.** Checkpoints are bound to the original job, frozen scene/camera/actual parameters/seed/RNG/sample intervals, and encoding version; recovery executes only missing valid segments. Full views are persisted independently, and readers of older versions continue to function normally.

**Acceptance Criteria.** For 2048² resolution, statistically measure tile count, fsync calls, write volume, peak memory, and recalculation after recovery; ensure no missing or overlapping samples after interruption at valid boundaries, and ensure full views are not re-rendered.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-11 Compression and Duplicate Archiving

**Audit Evidence.** S5 applies ZIP compression again to already compressed media; training packages separately archive common media.

**Scope and Source Code.** S3 collection, S5 packaging, and shared storage. `src/capabilities/dataset_authoring/production.py` (archive_bundle/package), native collection encoding entry points.

**Remediation Mechanism.** Native collection arrays use Zstd lossless compression and versioned containers according to format; archives of compressed media use adaptive compression strategies; GLB/textures/native arrays are shared by official version. Common packages, authority, and training packages are generated based on manifests, reusing common physical objects and completed archive fragments, ensuring final packages are independently readable.

**Reuse and Recovery.** Reuse based on finished product version, package type, partition, and archive format; modifying questions or media only invalidates related manifests/archives. Failures recover from persistent manifests, using data disks for large files and temporary space.

**Acceptance Criteria.** Compare logical and physical size, compression ratio, CPU, disk writes, and export time for real artifacts from the same three rooms. Ensure lossless decoding at each layer, strict correspondence between common packages and private ground truth, and delivery according to official permissions.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-12 Duplicate Scanning for Staged Publishing

**Audit Evidence.** Private staged publishing scans the entire directory each time; a version comparison index is already available.

**Scope and Source Code.** Persistent artifact publishing, all stages. `src/storage/operation_outputs.py` (OperationOutputs.publish/persistent_outputs).

**Remediation Mechanism.** Leverage write-time change manifests on existing OperationOutputs and publishing indices; register official versions and events only after temporary writes/atomic publishing are complete. Concurrent publishing is coordinated using existing controlled writes and task identities; recovery verifies actual files against pending commit manifests.

**Reuse and Recovery.** Unchanged files and indexes are reused directly; only changed dependencies enter scanning/copying. Large media use controlled shared references; interrupted exceptions only reprocess uncommitted/published items, while historical versions remain readable.

**Acceptance Criteria.** Count full-directory scan items, actual copied bytes, and duplicate publications; ensure no half-finished artifacts are visible after concurrency/interruptions, official versions match receipts, and authorization boundaries function correctly.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-13 Workbench Pagination and Duplicate Image Reads

**Audit Evidence.** The workbench performs a full JSONL scan for every pagination request and re-reads each image from the beginning to the target entry.

**Scope and Source Code.** DSH Workbench, S1–S5 states, and media. `src/dsh/workbench/projections/public_artifacts.mjs`, `src/capabilities/dataset_authoring/item_index.py`, `src/ui/workbench/`.

**Remediation Mechanism.** Reuse question offsets and data version indexes for direct positioning; cache pagination/filtering and global counts by version; use streaming/Range services and versioned addresses for media. Task trees, stage artifacts, and report timelines share official state, display actual missing items, and restore original UI requirements per Section 3.

**Reuse and Recovery.** Same-version views reuse completed indexes, HTTP caches, and quality receipts; session switching respects original scope authorization. Incremental updates occur on version changes; old images and answers must not leak into new questions.

**Acceptance Criteria.** Test latency, request volume, and peak memory for pagination of thousands/tens of thousands of questions, multi-image loading, narrow columns, dynamic annotation, and S5 downloads in the original session; confirm visibility of actual answer images, answer programs, and real official packages.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-14 Proxy Whole-Block JSON and Base64

**Audit Evidence.** The proxy still buffers FLUX b64_json and client image/mask Base64 inputs.

**Scope and Source Code.** Model proxy, image analysis, and cross-machine transfer. `src/service_access/http_tools.py`, `src/server/deploy/model_pool.py`, `src/capabilities/isaac_sim/grpc/transport.py`.

**Remediation Mechanism.** Prioritize existing proxy support for binary streams, shared disk references, and connection reuse. Upload images once as authorized immutable references; reuse objects for SAM3/DA3/TRELLIS; use official file/binary interfaces and end-to-end backpressure for FLUX images and large arrays. Maintain compatibility with legacy JSON/Base64 calls, decoding once at necessary boundaries.

**Reuse and Recovery.** Bind upload source version, permissions, and request identity to cache; avoid re-uploading the same file for the same task; recover from transfer failures by chunk or original provider receipt. Retain real file publication and validation versions for cross-machine access.

**Acceptance Criteria.** Compare current proxy against real 4K concurrent requests, separately measuring encoding, upload, inference, download, disk write, peak memory, throughput, and P95. Ensure GLB and PBR data consistency; validate cross-machine shared disk and gRPC with original samples.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-15 Health Probe Overhead and False Degradation

**Audit Evidence.** Autoscaler probes every 4 seconds, router every 3 seconds; refresh clears some old health snapshots first.

**Scope and Source Code.** GPU capacity and health observation. `src/server/deploy/corex_autoscale.py`, `isaac_fleet.py`, `corex_telemetry.py`.

**Remediation Mechanism.** Share one health snapshot per host with observation version/time, updated atomically; update corresponding devices promptly for real leases, isolation, and completion failure events. Merge autoscaler and router probes; slow probes retain valid last state with timestamp.

**Reuse and Recovery.** Reuse probe results for same instance/device generation; re-verify expired/faulty states based on actual status. Concurrent role migrations follow P0-05/P1-13 leases.

**Acceptance Criteria.** Simulate slow probes, process failures, and parallel migrations; ensure no instantaneous false degradation or erroneous admission of isolated devices; compare probe requests, subprocess count, CPU usage, and scheduling response.

Implementation Status: Pending implementation and acceptance; this is design refinement.

### P2-16 Full Directory Scan After Task Code Completion

**Audit Evidence.** Scan up to 10,000 directory entries in the workspace after `task_code` execution.

**Scope and Source Code.** `task_code`, published after S2/S4 generation. `src/server/task_workspace.py` (`_artifacts/run_task_code`).

**Remediation Mechanism.** The existing sandbox execution entry point records lists of actually added, modified, and deleted artifacts; artifacts are atomically registered in a controlled output directory. Upon successful execution, metadata is read and published according to the list. Only in cases of exceptions or legacy entry points is the necessary scope verified against checkpoints.

**Reuse and Recovery.** Reuse existing artifact indexes by workspace and task ID; do not re-traverse already registered versions. Path references follow P2-04. Failed retries retain already published artifacts and formal side effects.

**Acceptance Criteria.** Compare file scan counts, metadata reads, and task finalization time in real large-scale problem directories. Verify correctness for added/modified/deleted artifacts, process interruptions, original sandbox permissions, and file reads.

Implementation Status: Pending implementation and acceptance; this is design refinement.

## 7. Addressed Historical Issues and Regression Focus

| Item | Audit Evidence | Status |
| --- | --- | --- |
| Large Asset Transfer | 582 MB USDZ shared drive 1.70s, 482 MB USDC 1.41s, view 24–26MB approx. 0.07–0.08s. | Improvement verified; focus shifts to export, compilation, and preparation time. |
| SAM3 Standard Actual Inference | 12/20 three worker requests 0.70–0.75s. | Fast path verified; see P2-06 for 242 local instance health issues. |
| TRELLIS Asset Reuse | Same input re-request 0.05/0.06s, corresponding to the same provider job. | Improvement verified. |
| Scene VLM Audit | Old policy8 successful calls median 109.9s, ~91s timeout for 100 calls; new policy9 five successful calls median 22.8s, slowest 28.6s, one cancellation. | Small sample improvement verified; continue statistics per single request. |
| Cross-session Owner Permissions | 29 boundary PermissionErrors across the entire library; no similar errors in post-fix samples. Current `scene-tools-20261219-review-repair` uses real owner scope and handles historical 403s. | Fixed, regression observed; retain cross-session continuation verification. |
| Timeline Report Summary | Historical 2053 requests, 1219 failures, 582 timeouts; profile currently `reportsEnabled=false`. | Report generation disabled. Use independent, limited-budget non-blocking method upon restoration. |
| Large GLB Chromium Loading | Previously SIGKILL/call timeout; after 12:09, 8MiB range read actually completed six-camera redraw. | New batch verified to pass loading; still observing browser startup failures. |
| Three.js vs Isaac Depth Deviation | Previously 16493/142221 common view pixels exceeded tolerance (~11.6%), original threshold 2%. Added native hybrid full RGB and ground truth fallback publication at 12:28. | Fixed, pending coverage acceptance; retain alignment verification required for geometry-only. |
| System Disk | 242 usage 92%, 37GB remaining, 8GB swap full; sampled CPU idle 94%, low I/O and memory pressure. 243 system disk ~59%, shared disk ~77%. | Temporary files and large artifact paths need investigation; current sampling shows no sustained system I/O pressure. |

### 7.1 Mapping Original Plan to Current Issues

To facilitate continuous revision, the table below maps earlier designs to existing issue numbers. The given experimental data in the table belongs to the original plan records; current implementation and effects are verified via formal receipts.

| Original Plan Focus | Implementation Location in This Version |
| --- | --- |
| 365 preset themes with continuous expansion; four-layer identity, independent layout quotas, and partitioning within the same layout | 3.6, P0-02, P0-03, P1-01, P2-08 |
| Three S2 entry points, task-driven CPU layout and state solving, association with original reference images | 3.6, P1-01, P1-06, P1-09 |
| VLM instance-level referring after image viewing followed by retrieval; asset gaps, material derivation, and joint adaptation capabilities | 3.6, P2-08, P2-09, P1-11/12 |
| SAM3 multi-instance upload in one go, DA3 parallelism and multi-view recovery, independent dependencies for occluded objects | 3.6, P1-01, P2-06, P2-14 |
| Independent model, mesh, and texture tiers; SMD/LoRA and CoreX attention; precision of critical components | 3.6, P1-11, P1-12 |
| PyTorch3D/PBR hybrid rendering, native ground truth, on-demand image/sensor/ray-tracing budgets | 3.6, P1-07 to 10, P2-03 |
| Pre-checks for support, scale and relative position, passability, exposure, materials, and views | 3.1, 3.3, P1-09/10 |
| Single-GPU safe residency, online isolation, health leases, cross-machine resumption, and dynamic resource allocation | P0-04/05, P1-05, P1-13/14, P2-15 |
| Direct GLB/PBR consumption, legacy format compatibility, large USD layer splitting and resumption, Zstd lossless arrays, avoiding copies | P1-06, P2-09/10/11/12/14 |
| DSH original presets, original sessions and task trees/reports, real artifacts/evidence/answer derivation pages | P0-01/07, P1-05, P2-04/05/13 |
| Consistent quality standards, controlled comparison across three rooms, formal 89 tasks with 1000 questions in 20 minutes | Section 8 |

## 8. Remediation Implementation and Formal Acceptance

### 8.1 Remediation Organization and Dependencies

All 37 items retain historical audit records; implementation scope is determined by the rulings in Section 0. Prioritize production correctness, then restore evidence, quality checks, and formal delivery for original jobs. For performance items, first address critical paths identified in measurements, then use controlled comparisons to determine subsequent changes. Shared behaviors are implemented in existing runners, quality receipts, scheduling, observation, and release entry points.

| Work Scope | Related Issues | Completion Criteria |
| --- | --- | --- |
| Production lifecycle, host recovery, tooling and deployment consistency | P0-01/07, P1-03/04/05/14, P2-04/05/07/15/16 | Original requests/jobs/sub-sessions can be resumed; real state, receipts, and deployment capabilities are consistent |
| Evidence contracts, template and generator versions, S1–S5 quality and pipelines | P0-02/03/06, P1-01/02, P2-01/02/03 | Real observations can be shared and admitted per templates; generated shards are reproducible; full program checks, spot checks, and fault recovery are automatically associated |
| Themes, assets, and model stages | P1-11/12, P2-06/08/09/14 | 365 themes are available; instance-level requirements precede retrieval; gaps are genuinely created; reuse, tiers, and actual provider timings are traceable |
| Native scenes, rendering, local solving, and GPU scheduling | P0-04/05, P1-06 to 10, P1-13, P2-10 | Frozen geometry and BVH are reusable; actual effective views do not require recomputation; card switching/leases are stable during faults; full program quality checks retain real artifacts |
| Storage, release, and workbench | P2-11/12/13 | Real artifacts and evidence are shared by version and losslessly readable; formal delivery is consistent with the user interface |

Source code changes are accepted via existing formal entry points and component receipts. New runs use corresponding valid configurations, while existing runs continue from their legitimate original versions. Deployment and regression validation span all work items; Qwen completes production using standard BenchForge tools; diagnostic tasks leverage existing real artifacts and legitimate control scenarios.

### 8.2 Control Validation and Regression

1. **Quality Check and Orchestration Regression.** Establish a representative regression set using saved original scenarios, evidence, questions, and error receipts, covering normal, boundary, occlusion, scaling, support, collision, exposure, material, wrong image, incorrect answer, leakage, ambiguity, duplication, permission, missing item, and trajectory cases. Explicitly record known ground truths for intentionally constructed defects; retain original evidence for real defects. Compare detection results, false positives, and missed detections before and after fixes rule by rule. Merge issues found by programmatic batch checks and independent model spot checks into the actual checkers.
2. **Three-Room Performance Comparison in Same Scenario.** For office, reception, and study/tea areas, fix reference images, seeds, scene/materials, tasks, camera positions, and quality standards. Vary asset model tiers, polygon counts, textures, capture resolution, and rendering budgets, then test combined solutions. For each of the three groups, report actual time under identical conditions, PBR and mesh integrity, key components, image quality/exposure, support, actions, geometric ground truth, and annotation alignment. Directly cite original receipts for high-spec samples with existing controls. Regress desktop scene generic support, scaling, cups/trophies, and original quality issues. Acceptance determines tiers based on actual object, relationship, and viewpoint pass rates.
3. **Shared and Incremental Regression.** For the same frozen scenario, record actual recomputed nodes, pose/relationship/camera changes, and checker execution counts for repeated executions, local asset/material changes, camera changes, local state changes, and single template modifications. Verify that outputs after cache reuse match cold executions. Combine the large USD original 344.06s historical baseline with 242 local/243 cross-machine return comparisons to separately measure export, transmission, disk write, compilation, and native import. Verify integrity of current gRPC/shared drive identical outputs, then compare HTTP throughput and peak memory using real 4K concurrent inputs.
4. **Theme Expansion and Coverage.** Use preset theme retrieval to execute three S2 entry points. Cover different references for similar objects, gaps requiring new creation, rejection of approximate candidates, layout module reuse, multi-image input, and state derivation. Verify duplicate recognition on the same base image, cross-state partitioning, independent layouts, and mandatory state criteria. Separately count reuse of existing scenes, new layouts, and new states.
5. **Stability and Recovery.** Use original jobs/real controls to check single-card failures, native context, gateway disconnections, service hot reloads, permissions, sandboxes, retries, and resumption of completed views. Prove capability with real per-card requests on two 32-card nodes; observe unhealthy cards, automatic isolation, and migration recovery under sustained multi-scenario pressure. Follow authorized single-card repair paths to avoid repeated service interruptions caused by individual worker stalls on the whole machine. Confirm rolling deployment using version/capability receipts from actual running components on 242/243. Record actual versions for changes to scene generators, output specifications, and quality checkers.

### 8.3 End-to-End Production Acceptance

Initiate new production requests using the original BenchForge formal entry point and Qwen/Qwen3.8-Flash-Next (current specific available model confirmed by formal configuration). Execute according to user-formally-specified scenario and data production configurations, timing from S1 order acceptance until S5 pass, qualified delivery package publication, and readability by the original DSH workbench. Record real 32-card capacity and resource configuration. Reuse existing historical scenarios according to currently planned allowed scenario sources and formal evidence; report independent layouts, mandatory states, cold assets, and reuse ratios together. Main acceptance is based on new actual S1–S5 run statistics, retaining same-scenario historical baselines for local comparison.

The goal is to **deliver at least 1,000 qualified formal questions covering 89 SpatialTree tasks within 20 minutes**. Verify each task's quota, difficulty requirements, independent layouts and mandatory states, native observations and closed-loop tasks, partitioning, real quality receipts, and final package according to the user plan. Dynamic, interactive, difficult scenarios, and rare types participate according to the original formal plan; total delivery count is deduplicated by question identity. Do not count candidates, duplicates, rejected items, unadmitted questions, or artifacts failing partition requirements toward the qualified count.

Historical automated review took 907 seconds. Under strict serialization, only 293 seconds of the 20-minute budget remain for other critical path work. Automated workflows and user-initiated early continuations are measured separately. Use existing gate-allowed dependencies, actual wall-clock runtimes, and receipts to prove overlap potential. The aforementioned P0/P1/P2 fixes should drive scheduling adjustments based on measured results; if targets are not met, document specific issues remaining on the critical path and evidence for subsequent remediation. Run multiple batches of real-world scenarios consecutively to calculate stable throughput based on actually passed artifacts; the previous desktop group's 7.21 qualified scenarios/hour serves as the historical baseline for comparison, provided sample sizes and formal quality requirements are consistent.

### 8.4 Metrics and Reproducible Delivery Evidence

| Metric | Statistical Scope |
| --- | --- |
| Formal Delivery and Throughput | Number of S5 accepted, published, and readable questions per total wall-clock time, deduplicated by Question ID. Report time to reach 1000 items, actual qualified questions and scenarios per hour. |
| Tasks, Scenarios, and States | Per-task quotas for 89 tasks, independent layouts, and mandatory states; cross-state question sources, partitions, and closed-loop evidence. |
| Template Independent Coverage and Evidence Supply | Frozen question slots, independent layouts/states/motions/decisions, conditional deficits, same-source question limits, complete question sets, fillable slots with existing evidence, actual new and supplementary collections, shared receipts, and duplicate merge counts. |
| Phases and Duration | Actual wall-clock time for S1–S5, critical path, program execution/model execution/user review/waiting, retries and recovery; P50/P95 and long tail. Cross-branch times are counted separately. |
| Quality Coverage | Applicable program rule coverage per phase, valid receipt count, first-pass rate, failure causes and impact scope, spot-check scope/sample size/actual defects, false positives and missed detections in independent regression, pending items, and final count of contract-compliant questions. |
| Reuse and Recalculation | Effective cache hits per asset/observation/measurement/check type, same-key merge counts, actual computation counts, objects/views/questions involved in local fixes, and duplicate execution counts. |
| Resources and Transfer | Real executability per card for 32 GPUs, effective busy time, queuing and idle reasons, leases/isolation, CPU/RAM/shared disk pressure, transfer and write bytes, peak memory. |
| Visual and Geometric Quality | Actual renderer, models and LoRA, geometry/texture tiers, resolution, sampling/bounces, PBR mapping, exposure, visibility, key components, geometry/sensor ground truth, dynamic consistency, and spot-check feedback. |
| Runtime Consistency | Actual loaded component/model/checker versions, original job IDs, receipt references, failure recovery records, real packages, and workbench display. |

After each remediation is completed, append the actual verification time, deployment version, job or receipt identifier, baseline and new results, and acceptance status to the corresponding item number. New issues discovered during implementation can be registered as supplementary sub-items under the original number or as new numbers, maintaining traceability of historical evidence.

### 8.5 Current Release Scope and Self-Service Entry

- The 242 central backend has been rolling-updated via the repository's existing listening sockets. DSH original entry authentication is normal; original links and tokens are retained. 243 mounts the same source code and handles worker-side tasks. The 243 source code mirror passed quota regression; the running versions of existing GPU workers were not individually verified in this round.
- Current DSH preset calls launch Python from shared source code each time. The existing 'Data Production' entry can use the new planned quotas, with the tool freezing quotas declared by template ID in `inputs.instance_quotas` to the corresponding single-template selection. The original plan continues to use frozen specifications. A new toolkit has been built in this round. Uninstalling old tool plugins during operation will cancel in-flight calls; the original DSH still uses compatible fields.
- Simple verification covers independent instances and same-source limits, combinatorial coverage, complete sharding, real pose evidence, reuse of multi-group identical specification collections, original trajectory checkpoints, template structural difficulty, and DSH lifecycle and observation continuation. The dedicated test database required for PostgreSQL regression of the full production graph is missing.
- The formal full-scale release status is still confirmed item by item according to Section 0. On-site priorities include converting supplementary collection indices to per-template bindings, compatible matching of richer evidence for smaller requests, cross-state question group recipes, and end-to-end formal receipts. Original job resumption after GPU failures, disk capacity admission, cross-workspace partitioning, and performance targets retain separate on-site acceptance records.

### 8.6 Collection Indices, Compatible Reuse, and Cross-State Question Groups

- The collection index matches formal evidence by scenario task, revision, batch, job, and view. Existing annotations can be bound by template ID or original admission record; missing media references are filled with identical frames. Only bare indices with supported deterministic protocols can automatically generate complete source records. Other gaps are reported according to the template.
- Static collections are reused based on scenario version, native camera position, rendering parameters, and evidence requirements. If the channels required for the same camera position are a subset of the formal seven-channel evidence package, a single collection is shared. New requests only fill missing or failed camera positions, reusing accepted frames and formal receipts. Different scenario states or rendering specifications are executed independently.
- New plans can freeze cross-state question groups. S3 validates different formal states under the same layout by member and reserves required members in the template quota. S4 uses the formal scorer to validate specified answer flips or invariance relations. S5 reviews sources, members, quotas, and delivery receipts for the entire group. Currently, template shards are the unit of progress.
- The central service on port 242 has switched along the original listening socket; the authenticated capacity query returns 200. The original DSH token-protected entry point returns 200, and the DSH process remains running. Port 243 loads the new contract from the same mount; the Isaac worker health interface returns ready. These three changes are loaded by the central backend and the operational process at each startup, while existing GPU workers remain running.
- Brief validation passed. The database integration fixture does not have an independent address configured; the full PostgreSQL flow still awaits formal receipt validation. Measured items for full remediation continue to use the criteria from Sections 0 and 8.

### 8.7 Capacity, Waiting, Partitioning, and Delivery Recovery

- The central service checks artifact disk free space before creating new heavy tasks, reusing already accepted original jobs. The artifact disk reserves 1 GiB by default, adjustable via the service configuration `minimum_artifact_free_bytes`. Collection scheduling stops accepting new collections when free space is low; in-flight jobs that have obtained native receipts can still recover. The capacity interface returns actual available bytes and admission thresholds.
- TRELLIS times query disconnections and stage stalls separately. Consecutive successful status queries only extend the progress observation window when the state or stage changes. If the budget is exceeded, the provider job ID is retained; re-entry first checks the same job.
- The same formal layout in registered workspaces on the same host and owner shares partition constraints. Historical workspace records are retained. Constraints across multiple workspaces are locked by layout; partition conflicts require revising the current allocation.
- S5 temporary archives are saved in the running private staging area. If the second package fails, the first package, whose input is unchanged and readable, can be reused in the next continuation. The batch receipt is published only after public, authoritative, and applicable training packages all pass checks.
- The central service on port 242 performs a rolling switch on the original port. Port 243 uses the same mount; the shared modules and Isaac health interface for this session have been checked. Authentication for the original DSH entry point passed. A read-only view of the specified thousand-question session shows the latest formal state is still awaiting evidence at S3, while S2 is complete.
- This validation used brief regressions, existing receipts, and read-only service queries. Full PostgreSQL integration cases, loaded versions of each GPU worker, throughput measured by actual artifacts, and per-card recovery still require corresponding evidence. The above results only record the scope that has been deployed and checked.

### 8.8 Code and Deployment Verification for This Round

| ID | Current Implementation and Remaining Items |
| --- | --- |
| P0-03 | New S1 freezes the recomputation contract for each template; S4 only checks templates used in the current shard and requires plan revision if the contract changes; old plans follow the original contract. Template admission, shard quotas, and merging continue to use existing mechanisms. Full versions of dependencies and scorers are not yet written into sub-session handover receipts. |
| P0-04 / P0-05 | Original jobs exclude stalled workers by executor generation, retaining original view checkpoints. Physical identity checks for new jobs have been added, retaining registered card migrations and original job routing. The two Isaac gateways on port 242 have been loaded in rotation; the worker on port 243 is healthy. Full card-by-card recovery still lacks on-site evidence. |
| P0-07 | The central backend on port 242 supports rolling switches on the original port. The active DSH profile still points to versioned scenario tools; loaded versions and compatibility reports for all running components are not yet unified. |
| P1-01 / P1-05 | S3 and S4 are connected by template shards; hosts can restore the original owner and pending observations. Question-group-level cross-shard progression and consistency of pending host event delivery have not yet been fully accepted. |
| P1-06 / P1-07 | Object mesh layer, chunked upload, and persistent renderer are integrated. Full material, transform, and camera independent recompilation coverage, along with BVH cache benefits, require empirical validation per Section 0. |
| P2-05 | Added hints for JSON pointer failure locations, available fields, valid array indices, and length constraints. Source code checks and DSH builds passed. The online session still loads the original versioned toolkit; hot unloading was not performed. |
| P2-06 | SAM3 model pool identifies stalls via joint image activity and completion counts, halting new request creation on that instance while preserving original session routing. It can resume accepting tasks once progress resumes. The 242 model pool has switched; authenticated health queries return two ready instances. Cross-instance recovery of incomplete segmentations from original requests is not yet deployed. |
| P2-11 | S5 archiving reuses input versions, storing compressed files directly. Lossless Zstd for collection arrays is not yet integrated into the formal read/write pipeline. |

Perform only targeted regression and service smoke checks. Data production is initiated by users via the original entry point.

### 8.9 S2 Large-Batch Acceptance Receipt Persistence

Writing acceptance results for 39 scenes to the runtime state triggered the 8 MiB limit. The ~1.2 MB frozen plan was successfully saved. Full per-scene capability details and designs are stored in the stage artifact accepted-scenes.json; the runtime state stores only stage status, acceptance counts, scene identities, and full receipt entry points. S3 continues to consume the original task_id and revision. Using existing receipts from the original batch for read-only replay reduced stage results to ~22 KiB, with full receipts for all 39 scenes remaining consistent. The central backend on 242 has been rolling-updated on the original port; 243 is confirmed to read the same source code. The next formal progression of the original session is executed by Qwen.

### 8.10 Stage Release and Shard Waiting

- BenchForge permission menu categorizes workspace modifications into those requiring human confirmation and those that do not. Full permission, auto-approval, and no-confirmation workspace modes proceed after stage artifact checks pass. Manual mode waits for the user to click continue and stops timing polling. Check failures retain reasons and re-verification entry points.
- When S2–S4 wait for active subtasks or managed preparation queues from the original session, the host allows the parent session to finalize. A single incremental handover notification is sent when shards are actually returned. The backend receives merged evidence according to the original plan and original jobs.
- The central backend and DSH workbench on 242 return production-receipts-v3 and stage-release-v1 respectively. The original session's stage release interface returns HTTP 200; the actual mode for full permission is automatic. Both machines use the same source code and central service; Qwen continues to handle formal production.
- The remediation table still has unclosed items. SAM3 on 242 has a backlog; 243 has loaded prompt-resume-v1, but cross-instance recovery at the pool layer has not yet formed a closed online loop. Isaac has five ready instances reporting hierarchical USD and BVH reuse; 18609 on 242 lacks the new capability receipt. The central backend reports Zstd availability, but per-instance receipts on the collection side are still missing. Targeted checks for question group combinations and shard receipts passed; the full production closed loop awaits confirmation from real receipts.


### 8.11 Dual-Machine Collection Compression and S3 Question Group Handover

- 18609 on 242 drained the native queue and then performed a rolling update along the original configuration. The scheduler returns ready; all six currently schedulable instances report capture_array_zstd=true. Hierarchical USD and BVH reuse loaded with the new collection client. Lossless round-trip checks on 242 and 243 cover six native array channels and legacy NPZ; the annotations.npz format within existing downloads remains compatible.
- The central backend performed a rolling update along the original listener. Targeted checks for independent freezing of complete S3 question groups, isolation of missing components in different question groups, S4 scoring contracts, and cross-state question groups passed. Formal S4/S5 production receipts for complete question groups have not yet been verified.
- Performed a read-only check on the original session. After eight previous idle failures, one real shard handover with preparationReady was read; no new in-place automatic continuation was observed. After this shard was returned, the original parent session completed one merge. The original Qwen session, tasks, and receipts are retained.
- The source code for 18523 on 242 has been switched; it was not included in the scheduler's ready set when reading the snapshot. Standby and unschedulable instances are not counted in the aforementioned six. SAM remediation is paused per current instructions.

## 9. Revision History

| Date | Update |
| --- | --- |
| 2026-12-20 | Established a 37-item P0/P1/P2 audit checklist based on full-library sessions, native receipts, and source code; recorded modified items and items pending testing. |
| 2026-12-20 | Revised quality review per user feedback: shifted from per-question model blind review and per-material reduction scheduling to template version admission, full-batch programmatic inspection, stratified sampling, and re-review of questionable instances. |
| 2026-12-20 | Clarified responsibilities for domain checks and self-checks at each stage; added versioned quality receipts and dependency-driven partial re-verification. |
| 2026-12-21 | Integrated original full-chain audit, two versions of S2 detailed plans, and the 365-topic list; refined mechanisms, dependencies, reuse recovery conditions, and acceptance criteria for the 37 remediation items. Restored omitted topics, four-layer identity, per-instance references, three S2 entry points, asset gaps, multi-tier budgets, hybrid rendering, storage, and workbench requirements from the original design. Unified S1–S5 full-batch programmatic quality checks, model sampling/anomaly re-review mechanisms, and three formal acceptance groups. |
| 2026-12-21 | Secondary review of the original 37 items; recorded per-item execution boundaries. Revised designs duplicating current source code; added public solvability, cross-run partitioning, batch-wide release, disk admission, and end-to-end budget acceptance. |
| 2026-12-20 | Incorporated template-matched independent instances, compatible collection merging, complete question groups entering S4, and S5 coverage reconciliation. Added template structural difficulty, evidence ablation, and legacy contract effective boundaries. |
