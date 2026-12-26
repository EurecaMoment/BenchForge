# BenchForge: Implementation Design for Four Benchmark Families

## 1. Objectives and Current Code Conclusions

This design targets four benchmark categories: static multi-view, temporal multi-view, real-scene object interaction, and RGB/IMU/point cloud/contact fusion. All four categories share BenchForge's existing S1–S5 production pipeline, SceneProgram, formal scene versions, collection receipts, template admission, independent instance quotas, question groups, sharding, and formal scoring. New capabilities are declared by templates, with collection and evaluation executed as needed.

Code inspection is based on the current shared source code (242/243) and online Isaac services. Source references start from the repository root; line numbers are for location, while specific modifications are defined by functions and contracts.

| Type | Current Capabilities and Evidence | Required Gaps to Address |
| --- | --- | --- |
| Static Multi-view | Both native services report multiview_frames, metric_depth, and instance_ids; the original D_pose_views shard contains 87 candidates, including dual views and calibration. | Inconsistency between actual answer image selection and model delivery; cross-view evidence required for tasks must be verified before and after collection. |
| Temporal Multi-view | Registered trajectories, native ticks, camera positions and rigid body states, indexed keyframes, and original job resumption are available. The G_traj_phys shard reports 95 candidates passing program validation. | Sparse camera poses, pure sensor trajectories, event coverage and visibility, and freezing/rendering of past ticks. |
| Online Object Interaction | Symbolic and C81/C82/C83 CPU PhysX replays are available, along with interaction_item step entry points and action scoring. | CPU execution configuration, import and control of real-scene joint assets, online model loops, and complete state restoration. |
| Sensor Fusion | RGB, depth, distance, normals, semantics, instances, validity bits, ideal IMU, and contact reports are available; public assets can be delivered with the formal dataset. | High-frequency IMU/contact history, RGB-D point clouds, unified public inputs, general packaging, and actual model delivery; scanning LiDAR lacks a native interface. |

Original thousand-question shard records also indicate evidence gaps in velocity comparison, release and free fall, physical intervention, end-effector, and joint interactions. The candidate counts above are self-reported by source shards and program check results; formal S5 delivery remains subject to service receipts from the original runs.

### 1.1 Isaac Physics Architecture Adapted for Day Count

The current implementation consists of OpenUSD, OVPhysX CPU SDK, COREX rendering, and BenchForge's native job orchestration. CPU PhysX is part of the execution chain of the existing Isaac simulation service, allowing physics computation to run independently of the full Isaac Sim Kit and RTX processes.

- `ScenePhysics` in `third_party/IsaacSim4A100/tianshu/physics.py:43–90` calls ovstage and ovphysx.PhysX, setting CPU mode. The physics world is established using actual USD rigid bodies and collision geometry.
- `ScenePhysics.read_contacts()` (lines 122–149 in the same file) reads contact objects, positions, normals, normal forces, and separation distances from native bindings. A missing/failure state should be returned if contact capacity is reached. Official reports currently provide contact normal components; full tangential forces or torques require corresponding verifiable sensing capabilities.
- `tianshu/worker.py:194–220` calculates ideal body-frame specific force and angular velocity from velocities before and after the last step and gravity; contacts are read from the last tick. Static or sleeping rigid bodies may not have contact reports. Preserve true reporting semantics.
- The online schema in `tianshu/gateway.py:19` already exposes imu, contacts, and sensor_bodies. Both port 18609 on 242 and port 19500 on 243 (accessed via routing) return ready. The code design is based on this existing interface.
- Native geometric annotations continue to come from the same scene and camera. Physics, sensor readings, and COREX RGB are bound to the same simulation state. Formal frames can be reused if task evidence specifications are already met. CPU physics is used only for tasks requiring dynamic, joint, collision, and contact states.

## 2. Unified Data and Execution Boundaries

### 2.1 Reuse Existing Pipeline

```mermaid
flowchart TD
    A[S1 Freeze template version and observation/action/scoring specs] --> B[S2 Validate scenarios and object capabilities]
    B --> C[S3 Match formal evidence and identify collection gaps]
    C --> D[Registered static frames and trajectories]
    C --> E[Independent scenario sessions/physics stepping/sensor collection]
    D --> F[Complete evidence for question groups]
    E --> F
    F --> G[S4 Freeze public observations and authoritative scoring basis]
    G --> H[S5 Batch quality checks and formal delivery]
    H --> I[Original model_eval entry point]
    I --> J[Static/temporal/fusion single-pass answering]
    I --> K[Step-by-step actions and observations in real scenarios]
    K --> K
    J --> L[Original protocol_scores evaluation and receipts]
    K --> L
```

S1 freezes requirements, S2 provides selectable real objects and scenario states, S3 supplements actual observations and action receipts for question groups, S4 forms questions/public assets/authority, and S5 validates consistency and delivery packages. Use existing `planner.py`, `production_steps.py`, `runner.py`, `production_stages.validate_collection`, `dataset_authoring.production.produce/package`, and `delivery_quality`. S4/S5 continue completed shards with their quotas and question group identities. During execution, Qwen continues to drive progress using original tools.

Three identity relationships span the entire pipeline.

| Identity | Content and Purpose |
| --- | --- |
| Scenario & Assets | task_id, revision, capture_token, layout_id, state_id, actual asset/joint versions; constrains source scenarios and partitions. |
| Observations | Original native job, view_id, episode, physics_tick, channels, camera/sensor and file versions; multiple templates may share. |
| Evaluation | Delivered dataset, item_id, frozen template/protocol/scorer versions, model, repetition index, online episode and step; used for recovery, recomputation, and aggregation. |

Private native annotations serve as the basis for answer calculation, while public files are selected based on the template's answering requirements. Native references for production/validation are stored in authority or formal receipts. Model public inputs use stable in-question labels and package-relative paths. Native job IDs, internal prim paths, absolute paths, and private ground truth are retained by the server.

### 2.2 New Fields and Compatibility Strategy

The following is a proposed data contract; field names will be aligned with the existing schema during formal implementation. Maintain current storage structures for media, assets, question_presentation, source_provenance, output_kind, and output_schema.

| Extension Point | Proposed Fields and Semantics | Activation Condition |
| --- | --- | --- |
| Template Execution Capability | observation_requirements includes view count/roles, events and time windows, required channels, coordinates and precision, and public/private field selection | Explicitly enabled for new templates/plans; written to existing template execution contracts |
| Public Input | question_presentation.observation_inputs references media/assets indices, labels, public availability times, and input representations; images reuse ordered references from image_display.evaluation | Explicitly declared for questions in new formats |
| Temporal Receipts | Optional event and sensor index file references, establishing associations between episodes, ticks, state snapshots, native jobs, and frames | New collection contracts request events or historical channels |
| Interaction Contract | Public interaction information and private executable specifications; frozen scenes, action types, initial states, budgets, and success criteria | New real-scene interaction templates |
| Sensor Manifest | public-sensor-observations/v2, referencing numerical pagination, calibration information, sources, and timestamps | New IMU/contact/point cloud or complex synchronization requirements |

Legacy plans retain their frozen template semantics; historical questions and delivered packages continue to read original fields and versions. Strictly parse v1; use explicit version branching for new required fields. Formal implementation deploys compatible readers first, then enables new writers. Freezing old program versions and affected dependencies is handled via existing generator_dependencies/collection_replay_contract mechanisms. Retain original version entry points until old runs complete to avoid requiring regeneration of entire batches of old questions solely due to shared file modifications. Prohibit forging dependency versions or accepting altered evidence to bypass admission checks.

## 3. Static Multi-Image

### 3.1 Source Code Integration

| Existing Entry Point | Remediation |
| --- | --- |
| `src/capabilities/task_catalog/execution_support.py`, `src/pipelines/benchmark/design/planner.py` | Freeze cross-image relationships and evidence supply according to accurate template versions. |
| `RetainedViewService.publish_views` in `src/capabilities/isaac_sim/retained_views.py` | Reuse single multi-camera native capture and independent publishing for each camera. |
| `RetainedRequests._spec/reserve/_subscribe` in `retained_requests.py` | Preserve full scene/camera/rendering parameter signatures; reuse existing subscriptions and compatibility channels in ProductionGraph. |
| `dataset_authoring/question_writing.py:158–223` | Validate and persist ordered public observation references; retain original media_labels and image_display validation. |
| `evaluation/benchmark/delivery_quality.py:164–180,402–430`, `reports.py:311–315,390–398` | Share public answer observation parsing to ensure consistency between review and actual model packet delivery. |
| `src/ui/workbench/components/gallery.js:82–126`, `src/dsh/workbench/projections/public_artifacts.mjs` | Use the same parsing results to display answer images and related images; complete required references in public field projections. |

### 3.2 Collection and Judgment

S1 declares the roles of different views and necessary common objects. S2/S3 select camera positions based on actual object geometry, camera projection, and visible pixels. Cross-view correspondence requires commonly visible objects/points and distinguishable baselines; occlusion problems require specified state differences. Standard independent multi-image problems obtain images according to their own contracts. Missing items identifiable via low-cost pre-checks are directly supplemented with camera positions, while formal evidence is still validated against native frames.

Reuse the original seven-channel acquisition package and ZIPs saved per camera position. In large batches, in-flight requests with the same scene revision + state + camera + capture settings are merged, preserving the original job. Internally, native batches sorted by request ID are separated from the public problem order; display, review, and inference input order are determined by explicit references in the problem definition.

Current model dispatch only iterates over row.media, while the workbench and quality inspection can select actual answer images (such as IDs, anchors) from assets. The unified parser must read according to the declared image_display.evaluation; ordered references allow images of matching types from both media and assets. Historical problems lacking explicit declarations retain the original evaluation order. If historical workbench answer images guessed by naming are inconsistent with evaluation, record them as legacy delivery issues pending verification, and have the original owner revise the executable contract based on existing problem evidence. New evaluation entry points avoid bundling related image folders into the input. Explicitly declared public calibration or measurement attachments are delivered with the problem when required by the model.

Acceptance uses existing formal single-image, dual-image, triple-image, and marked-image attachment problems. Capture image references, image count, order, image numbers, and resolution from model invocation requests, and cross-check with UI and S5 review inputs. Verify that only the missing compatible camera position is supplemented when only one is missing.

## 4. Temporal Multi-Image and Key Event Acquisition

### 4.1 Priority Fixes for Actual Defects and Test Issues

| Issue | Precise Location | Fix and Risk Boundary |
| --- | --- | --- |
| Sparse image acquisition loses camera position updates | In `scene_library/trajectory_samples.py:154–161`, change is initialized to None, then camera_world is read conditionally on edit and change. Samples without RGB therefore fail to save the camera position for the current edit. Reproduced using existing native_sample fixtures. | Directly verify edit_result.camera_world by camera key and update the saved pose. Even if there is no edit in the next frame, validate the actual camera matrix. Maintain calibration validation for legacy continuous image acquisition. |
| Body-only trajectories cannot pass full clearance checks | `trajectory_collection.py:47–50,80–81,107–108`. The interface allows body_path-only and empty capture.indices, but the actual _frozen_native_clearance reads camera_path for all tracks. | Extract cameras only from tracks possessing camera_path. Real rigid body geometry and clearance checks proceed as usual. Cover pure sensor trajectories via the formal collect_trajectories entry point. |
| Registration compliance tests throw AttributeError | `registered_episode_receipts.py:27–38` uses AccessScope.ledger_namespaces; the real class has this attribute in `database/access.py:35`. The test's SimpleNamespace lacks the attribute. | Prioritize fixing test fixtures, using real AccessScope to regress current workspace, authorized legacy namespaces, and rejection of unrelated owners. Add empty compatible namespace defaults only if legacy internal calls exist. Retain host/session/account/workspace comparisons. |
| Camera clearance test along the path did not raise the expected error | `trajectory_collection._plan:96–98` runs the author geometry pre-check only when `validate_only` is explicitly set and the initial state is complete, whereas the failing test invokes the default branch. The formal entry point uses `_frozen_native_clearance`, employing actual 3D geometry before editing. | Separately validate the author pre-check and formal 3D clearance. Test two endpoints that are safe but pass through walls, low obstacles, and support surface movements using actual obstacles, carrier dimensions, and inherited initial states. Decide whether to modify the algorithm based on formal path test results. |

The last two items have been deterministically reproduced; existing evidence indicates inconsistencies between test entry points or fixtures and the actual implementation. When modifying code, first correct test assertions, then further confirm the formal path. Avoid relaxing existing correct permission and physical checks into permissive admission criteria.

### 4.2 Template Event Specifications

Add optional event requirements to `episode_requirements` in `task_catalog/execution_support.py:303` and the frozen template contract. Event types initially cover object displacement/velocity changes, visibility changes, release/landing, collision/sustained contact, joint state attainment, accepted actions, and trajectory passing through target regions. Each event uses actual native object identities and executable predicates, with thresholds determined by template and task precision.

For example, to 'observe position changes after an object is pushed,' the template can declare the following structure. All numerical values illustrate the contract form only; production values are selected based on objects, states, and measurement targets.

```json
{
  "event": {
    "kind": "body_displacement",
    "subject_role": "moving_target",
    "threshold_m": 0.10,
    "minimum_duration_ticks": 3
  },
  "window": {"before_ticks": 4, "after_ticks": 8},
  "observations": [
    {"role": "before", "channels": ["rgb", "depth_m"]},
    {"role": "after", "channels": ["rgb", "depth_m"]}
  ],
  "visibility": {"target_role": "moving_target", "check": "sufficient_visible_pixels"}
}
```

S1 Pre-check whether the scene and capabilities can generate the event. S2 Verify target objects, rigid body/motion conditions, and camera layout. S3 Determine if thresholds are met based on actual step receipts. Define the purpose of keyframes before and after the event, avoiding forced uniform frame counts, frame rates, and physical trajectories for all temporal tasks. Videos, static images, and atlases with temporal information are handled according to template requirements.

### 4.3 Event Scheduling, Snapshots, and Collection

Currently, `trajectory_collection._advance` uses the bound imported world, `ledger.samples`, `pending`, and `DurableTasks` to sequentially execute edit → physics step → optional image capture → observation. `capture.indices` only supports pre-selected samples. The new event layer is implemented on this foundation, reusing the original world and `request_id`.

1. Initialize the frozen scene, binding target rigid bodies, camera positions, event definitions, and initial states.
2. Within the predetermined observation window, allow the original CPU PhysX step to record required states. Sampling intervals are determined by the shortest pending event and task error margins. For instantaneous events like contact, use high-frequency reporting within the same physics job or per-tick sampling to avoid large steps skipping events.
3. Save native state samples and event boundaries. The front frame buffer retains only the window required by the contract. For moments requiring full PBR RGB, the renderable scene version for the corresponding tick must be frozen before advancement, referencing the real scene and camera calibration. Low-cost previews are used for visibility localization.
4. Upon event trigger, freeze the current frame and schedule the post-event window. Reuse existing formal frames with the same tick and camera position. Proceed to registered trajectory admission once necessary windows are complete.
5. Perform programmatic checks on the actual mask, projection, and distinguishability of key targets in specific frames, explicitly reporting missing events, missing time windows, targets out of frame, or evidence specification mismatches. When re-capturing invalid views, bind to the same frozen state.

Current checkpoints save job and view progress. Subsequent rendering of past ticks requires verifiable raw state snapshots. Distinguish two capabilities:

- **Frozen render state** saves the visible scene geometry, actual object/joint poses, materials, lighting, and cameras for that tick. Used for subsequent image capture of this historical state. Share static USD layers and assets where possible, saving only changed layers and matrices. Color, depth, instances, and states must be aligned.
- **Physics continuation state** additionally saves velocities, joint degrees of freedom, controls/constraints, physics clock, and internal states required by the actual engine. If the SDK can only preserve partial state, first maintain the same CPU episode execution context. After a process failure, replay recorded actions from a verified recoverable checkpoint or frozen initial state, and continue only after verifying key state consistency. Do not treat USD containing only poses as a complete physics continuation snapshot.

In the initial implementation, prioritize online localization events with frame freezing/capture at the corresponding timestamps. Delayed capture from historical snapshots will be enabled only after consistency is proven via independent small-scale regression tests. Existing index-based capture and capture budget paths remain available. Sampling requiring keypoints is densified according to task precision, while other physical ticks do not generate additional RGB rendering tasks.

### 4.4 Registration, Time, and Delivery

`registered_trajectory._register_episode/_register` establishes traceable registration via original import/step/observe/capture jobs and owners. The legacy schema is `benchforge.registered-native-trajectory/v1`, currently recording actual native jobs, fixed dt, time, trajectories, and frames. New events and high-frequency arrays use private external files with small indices to prevent runtime JSON bloat. Explicit new versions are used when introducing mandatory fields or semantic changes. The reader supports v1 and new versions, maintaining original capture_token, permissions, paths, and version validation.

`trajectory_samples.sample_evidence` validates that step, observe, and capture occur at the same tick, dt remains constant, and ticks strictly increase. Timestamps for new high-frequency channels use original sampling ticks. Time origin, units, and corresponding engine steps are determined by server receipts. The initial version uses fixed dt; if variable step sizes are required later, cumulative simulation time will be stored separately. Multi-camera and sensor channels share the same episode timeline; the display side locates data by time index rather than hard-pairing by array row numbers.

`trajectory_evidence.validate_native_episode` currently validates sample and public RGB counts against TRAJECTORY_REQUIREMENTS, preventing `record_trajectory` from serving as a genuine interaction receipt. New event templates append event/channel and viewpoint validation according to the frozen contract. Evidence validation remains integrated with existing independent instances, question groups, and shards. Window slicing, densification, and re-running from the same initial state for a single trajectory are attributed to the corresponding original instance source and counted according to template independence rules.

### 4.5 Centralized Acceptance

- Read-back of legacy continuous multi-frame trajectories, legacy registrations, and valid legacy ledgers.
- Sparse camera movement without subsequent capture, rigid-body IMU/contact without RGB, camera trajectories, and multi-camera synchronization at the same tick.
- A verifiable displacement or contact occurs in a small real physical scenario, generating official images and native receipts within valid pre-, during-, and post-event windows.
- Specific validation results are returned for events occurring off-screen, brief contacts spanning sampling intervals, misaligned ticks, and using subsequent states to impersonate past frames.
- Recovery of original jobs after disconnection, continued reuse of captured frames, and prioritized handover of complete question groups. The program reports missing conditions, independent instances, and reusable observations.

## 5. Interaction Benchmark for Model Operations in Real Scenarios

### 5.1 Existing Closed-Loop Entry Points and Specific Gaps

The `interaction_step` and `interaction_item` branch of `evaluate` in `src/capabilities/evaluation/benchmark/protocol_scores.py:41–60` accept action prefixes and return observations and completion status. `src/dsh/tools/benchmark/contracts.mjs:414` exposes existing call contracts. `play` and `review_episode` in `template_review.py:316` support replaying success/failure controls. The `executed_actions` branch in `answer_scoring.score:136` supports scoring from execution results. These entry points will continue to be used.

C81 grasp-and-place, C82 drawer, and C83 close-after-insertion currently use the existing `physx_episode_worker.ManipulationWorld` with fixed micro USD scenes and PIL side views; the entire CPU subprocess is re-run for each action prefix. This existing path is available for regression and corresponding legacy tasks. Real BenchForge scene interaction requires binding actual meshes, joints, controllers, and native feedback from accepted scenes to a new execution version.

BENCHFORGE_ISAAC_CPU_PYTHON is unset in the current central process, and the default interpreter lacks ovphysx and ovstage. native_run falls back to it at `physx_episodes.py:20`, causing actual runtime failures for original C81–C83 candidate production. During implementation, use the existing CPU PhysX Python interpreter managed by deployment, verify numpy, pxr, PIL, ovphysx, ovstage, and real small-step execution, and return an independent interaction capability readiness status. Configuration is provided by the original formal deployment, reusing existing server configurations and process entry points.

### 5.2 Real Assets and Scene Sessions

S1 determines required action and object capabilities based on template declarations. S2 validates active joints, axes, limits, colliders, expected movable parts, control bindings, initial states, and observation cameras in the actual USD. Standard Mesh/GLB assets without joints can still be used as rigid bodies. Objects requiring opening/closing need native joint assets; TRELLIS full static meshes provide appearance, while actual movable parts are supplemented by suitable USD joint/part assets and validation.

The existing `open_scene` in `isaac_sim/tool_api.py:105–163` can validate exports from accepted_package, reuse uploaded assets, and create independent sessions. Each evaluation model, task, and repeated run creates its own session via this path, ensuring consistent frozen initial states. The physics world is isolated from production original jobs and worlds of other models.

There are two actual branches for import:

- `asset_import` in `a100sim/scenes/sessions.py` preserves authored USD references when fix_base is omitted. open_scene already uses this path. Prioritize scene import preserving topology.
- Normalized import with explicit fix_base disables imported sub-bodies and wraps them into a single rigid body. Currently, `capture_contract.native_import_arguments:10–17` always passes fix_base. When assembling joint assets upstream, select the existing topology-preserving branch based on actual articulation; extend formal import options only if additional unit normalization is required. Preserve default behavior for standard rigid bodies, validating real joint axes, range of motion, mass, and scale.

### 5.3 Real Action Contracts

Current retained scene.edit only supports transform and semantic modifications. Add a controllable native operation family, recommended as physics.act. It is implemented via actual CPU PhysX tensor/constraint/driver operations and consistently registered in the existing gateway catalogue, resource_access, actual worker parameter validation, and tool schema.

| Action Capability | Implementation and State Validation |
| --- | --- |
| Joint Target and Wait | Map to validated prismatic/revolute joints in independent real scenes, using existing physx_episode_worker.drive and tensor binding as interface reference. Verify axes, coordinates, units, ranges, and actual read-back. |
| Gripper/Grasp-and-Place | Implement grasping, moving, and releasing via controlled end-effectors or actuators with real collisions/constraints. Verify grasp establishment, object following, release, and stable placement; preserve real controller capability boundaries. |
| Force, Impulse, Velocity Control | Apply forces to target rigid bodies via validated PhysX capabilities, binding time windows, units/coordinates, and control limits, confirming actual results with native read-back. |
| Robot Motion | Enable corresponding motion tasks only when native controllers, joints, contacts, and actor_states are available and pass regression tests. Mobile observation platforms continue to use existing trajectory modes. |

Model actions use public object and joint IDs with controlled parameters. The server maps these to internal prim/joint identifiers; models can autonomously select targets and strategies within valid action domains. Action constraints derive from scene/object physical limits and actual task budgets. When tasks require maintaining success for several ticks, private programs verify the actual state.

Recommended fields for a single-step request include session_id, step_index, expected_state_version, action, physics_steps/dt, and optional sensor observation requirements. Native operations execute the following atomic semantics within the original session lock:

1. Verify scene, permissions, current state version, and step index.
2. Validate action parameters and apply forces to actual controllers/joints/objects.
3. Advance physics, reading rigid bodies, joints, contacts, events, and clock.
4. Commit action receipt and new state version, freezing the snapshot for subsequent real image capture.
5. Native collection and observation generate model-required feedback within the same state version and tick.

If action requests and observations are split into multiple jobs, the previous action state must remain frozen until the required feedback frame is complete or an independently renderable snapshot is published. Stepping/image capture queues reuse existing CPU/GPU resources and health policies. Currently, `ScenePhysics` initializes from USD each time; persisting joint state requires prior validation. If full physics restoration capabilities do not yet meet requirements, maintain the episode within the same bounded CPU execution context, using independent state snapshots for rendering to reduce reconstruction overhead.

### 5.4 Recovery and Execution Consistency

Reuse DurableTasks from `grpc/tasks.py`, `storage/native_jobs.py`, session locks from `tianshu/fleet_queue.py`, and commit markers from `tianshu/scene_executor.py`. Server records for each evaluation episode should include dataset/item/model/repetition, original native session/import job, frozen template and controller versions, step index, action, actual job, state version, observation paths, and final state.

- If a step request matches the frozen action, return the original submission/observation receipt. If a different action is received for the same step index, report a state conflict and re-fetch the current state based on the actual version.
- Handle model API failures separately from physical execution failures. Once a model action is committed, network retries query the existing job to avoid applying the same force or driving repeatedly.
- If a worker exits before commit, recover from the last recoverable state; after commit, complete existing publication transactions and feedback image delivery. Episodes where physical state recovery cannot be verified retain full failure evidence, using controlled replay from the same initial state to determine if continuation is possible.
- Real scene state snapshots extend `physics_state.snapshot_physics` with existing rigid body poses, linear and angular velocities, additionally preserving joint positions/velocities, drive targets, grasp constraints, controller states, physics time, random states, and data required for deterministic replay. First validate write/read-back and recovery errors in small SDK experiments before enabling cross-worker recovery. Original job state records and completion frames remain unchanged.

### 5.5 Closing the Loop for Actual Model Evaluation Execution

In `reports.model_eval`, select the execution branch based on the delivered protocol. Extract existing model request/authentication/parsing/timeout logging logic for reuse in single-answer and interactive modes.

- Read initial public observations, action contracts, and task descriptions.
- The model returns structured actions. The server validates and executes physics.act or the corresponding existing symbol/replay protocol.
- Obtain public feedback for the same state, append to the history accessible to the model, and proceed to the next step. History visibility is controlled by the original template's history_access_mode and observation contracts.
- Until goal achievement, task failure, or budget exhaustion. Save public inputs, model responses, action submissions, native states, and terminal receipts. Output current state and private oracle separately.

`protocol_scores.interaction_step` retains historical action prefix reads; the new real-scenario version uses created evaluation execution sessions and step receipts. The new model auto-loop and `template_review.play` use the same protocol execution/public observation filtering logic. No need to re-execute the full action prefix to compute each step. During formal scoring, verify consistency of episode, template, dataset, initial state, actions, native state, and terminal state; consume verified receipts directly. Old executed_actions remain deterministically replayable.

Score real-scenario tasks based on actual success predicates (joint displacement, grasping, releasing, stable placement, containment, closure, etc.), accepting all contract-compliant policies. Separately record success rate, action count, simulation time, input/action errors, and execution failures; predefine scoring for illegal model actions and coverage statistics for service failures/input incompatibilities, displayed along existing grouped scoring reports.

### 5.6 Centralized Acceptance

First run existing CPU small templates for C81/C82/C83, passing regression tests for real dependencies/physics receipts. Then, Qwen uses accepted real scenarios to complete small drawer task validation; experimental models use the actual model_eval loop to generate actions and receive Isaac RGB feedback, determining success via measured joint displacement and hold state. Validate different legal success policies, failure/budget overrun, illegal model actions, and disconnect-resume with the same initial state. Extend the same tests to pick-and-place, containment, and physical interactions based on actual control capabilities. Check that standard rigid body/static multi-image, historical symbolic replay, and old physics problem scoring maintain the original contract.

## 6. RGB, IMU, Point Cloud, and Contact Fusion

### 6.1 Acquisition Interfaces and Data Definitions

| Channel | Current Source | Implementation Design |
| --- | --- | --- |
| RGB | Retained scene.capture and existing PBR renderer | Follow existing formal frames, tiered rendering, camera calibration, and acquisition receipts. Event frames are rendered from corresponding frozen states. |
| IMU | OVPhysX rigid body state last-step differential | Retain ideal IMU specific force, angular velocity, and sensor coordinate conventions. Extend explicitly requested sampling history. Raw state, ideal model, and external real/noisy sensor reads each carry their respective sources. |
| RGB-D Point Cloud | Existing formal metric axial depth or distance maps, validity bits, and camera calibration | Reuse back-projection math to generate real visible surface points, represented in per-frame or common reference coordinates. |
| Contact | CPU PhysX native contact reports | Retain object pairs, points, normals, normal forces, separation distances, and original ticks; select sampling history per task. |
| Other Existing Geometric Channels | Depth, distance, normals, instance and semantic masks, validity bits | Continue supporting formal reads, S3 ground truth browsing, and template-specific usage. |

Existing calls in `tianshu/worker.py` default to returning only the last tick. New physics.step requests optionally specify sampling strategies, defining sensors, objects, and sample step numbers/intervals to record. Accumulate samples within a single native physics job; old calls retain the original last-tick return. High-frequency data is written to independent pages and time indices to avoid large JSON duplication per frame or per-tick process launches. Explicitly report the actual range of sampling steps completed in this run. Multiple sensors may have different sampling rates; RGB captures keyframes per event or template requirement.

IMU is explicitly defined as ideal body-frame specific force and angular velocity, derived from native PhysX velocity and pose calculations. Let world-frame linear acceleration be a, gravity be g, and rotation from body to world be R; ideal specific force is Rᵀ(a−g). The current implementation uses the last sub-step velocity difference, with units converted according to USD metresPerUnit. If bias, noise, drift, or mounting lever-arm effects are required, define additional sensor models and seeds, and save the actual configuration. Pose estimation tasks default to selecting only contract-permitted readings; internal orientation_world_xyzw is available for private recomputation.

Contact records distinguish between collected with report, collected with empty report, not requested, and collection failure/truncation. Empty reports may originate from dormant objects. Conclusions regarding contact appearance or disappearance are drawn only when supported by actual reports or verified relevant state/judgment rules. Object IDs are handled via public mappings to prevent leakage of internal prim paths. Normal force units and directions are verified against SDK measurements and are not extrapolated to represent all components of a full force sensor.

### 6.2 Point Cloud Coordinates and Sources

The existing `capabilities/data_acquisition/measurements/public_measurements.py:133–164` implementation of `PublicReconstruction.points` performs back-projection/fusion of object points based on public depth, K, pixel center offset, and `T_reference_camera_optical`. Reuse its computation and calibration reading, applying the independently reusable mathematical parts to full-frame point clouds or declared region point clouds, while maintaining existing object reconstruction entry points and computation caches.

Axial depth back-projection uses `p_c = z K⁻¹[u, v, 1]ᵀ`. If the source is an Euclidean distance map, normalize the ray direction first, then multiply by the distance. Transform optical camera coordinates to the common coordinate system via the explicit `T_ref_camera_optical` transformation. Colors are taken from the corresponding pixel in the same calibration frame, preserving valid bits and necessary pixel mappings.

Geometric coordinates must be explicitly handled:

- `retained_view_output.frame_output` uses the USD camera-to-world matrix, -Z forward, +Y up, and column vector conventions, with the native K principal point at W/2.
- Existing public measurement cards store `pixel_center_offset_px` and `T_reference_camera_optical`. Generic auxiliary pinhole cameras may use an integer center convention of (W−1)/2. New point clouds always read source calibration data and do not re-guess intrinsics or pixel centers.
- Point clouds use meters, with explicit coordinate systems and transformation directions. Multi-frame fusion in dynamic scenes must explicitly align to the same physical state per the template, or apply actual motion compensation. Sensor 6DoF calibration uses an explicit quaternion order.
- Point clouds retain all points required by the task; if scaling down is needed for transmission or UI browsing, fixed sampling or chunked reading is specified by the frozen input specification. Point cloud evaluation input representations and reproducible sampling parameters are written to the evaluation receipt. Raw depth and full-specification evidence are downloadable according to original permissions.

The current two live catalogues lack native scanning LiDAR. The initial point cloud support includes RGB-D back-projection results and authorized external LiDAR acquisition data. The latter requires source validation proving time, units, and calibration. If the template requires simulated LiDAR, formal sensing operations are added based on existing geometric rendering intersection queries, generating samples according to actual scan angles/frequencies, per-point clocks, ranging ranges, echoes, and motion states; intensity and noise are declared only after implementing corresponding models and acceptance. Scanning/point cloud operations first reuse geometry and BVH, without changing the PBR image main rendering path. Validation uses known target planes and samples at various angles, distances, occlusions, and motions; capability support is opened only after real receipts.

### 6.3 Public Sensor Manifest v2

`dataset_authoring/production.py:50–72` currently strictly validates `public-sensor-observations/v1`, including lidar, trajectory, and measurements, referencing `.npy` pages. Its `validate_public_assets`, `copy_public_assets`, and `packaged_public_assets` already have relative path closures, numerical matrix, and file version checks, with assets present in formal production packages. Extend this mechanism to add v2; do not directly inject new fields into v1.

Suggested manifest schema (this is a new format design, not existing implementation):

```json
{
  "schema": "public-sensor-observations/v2",
  "sensor": "imu",
  "source_kind": "ideal_physx_derived",
  "sensor_id": "imu_1",
  "time": {
    "clock": "episode_sim",
    "origin": "episode_start",
    "unit": "s"
  },
  "frame": "sensor_body",
  "columns": [
    {"name": "timestamp_s", "unit": "s"},
    {"name": "ax_m_s2", "unit": "m/s2"},
    {"name": "ay_m_s2", "unit": "m/s2"},
    {"name": "az_m_s2", "unit": "m/s2"},
    {"name": "wx_rad_s", "unit": "rad/s"},
    {"name": "wy_rad_s", "unit": "rad/s"},
    {"name": "wz_rad_s", "unit": "rad/s"}
  ],
  "pages": ["imu_000.npy.zst"]
}
```

The actual format can follow existing 2D numerical pages and public JSON indices. Use the following field contracts only for corresponding channels.

| Channel | Suggested Content for Public Page | Required Validation |
| --- | --- | --- |
| IMU | Time, tri-axial specific force/angular velocity, optional fields as required by the problem | Time monotonicity, actual physical sampling receipt, units, body coordinate system |
| RGB-D point cloud | XYZ, optional RGB, frame or point time index, corresponding calibration | Scale, geometric and projection consistency, valid points, field types |
| LiDAR | XYZ/polar coordinates, corresponding time, optional actual ring, intensity | Source and calibration of real sensor or validated simulation model |
| Contact | Public object pairs, tick/time, position, normal, normal force, separation distance, and per-tick reported state | Object mapping, contact source, force units, valid sampling range |

Variable-length contact events may use separate numeric page configurations for integer object mapping tables, tick offsets, and state manifests. Point cloud per-frame time allows all points in a frame to share the same tick; scanning LiDAR uses its actual sampling times. For multiple contact points per tick, internal array times may be identical, with indices incrementing by tick. Any temporal validation respects the true semantics of the channel.

The new manifest reuses the approved assets closure and file-relative references. Adds checks for NPY.Zstd decompressed numeric types/shapes, axis units, time, and record source consistency. Private authoritative records retain task/revision/capture_token, episode, sensor-native job, and file versions; public manifests contain only stable labels, data, and calibration required to complete the task. Large arrays are excluded from prompts and the main runtime JSON body.

### 6.4 Evaluator Actual Delivery

Evaluation input gaps are primarily in `evaluation/benchmark/reports.py`. public_row only projects id/question/media/choices/answer_type, generic package only copies media, and model_eval only generates image_url. Since the official S5 package already publishes public assets, it should read from and unify processing with the main production/delivery contract, rather than adding an isolated packager.

1. Use image_display.evaluation in existing question_presentation for visual input order, plus explicitly declared sensor manifest references in observation_inputs. Preserve original array indices to avoid index changes caused by copy_public_assets deduplication; store only one copy of identical files. The normalized output of validate_spec must preserve validated new fields. Currently, validate_spec only copies known fields.
2. Use the same public resolution logic for S4/S5 checks, generic package, model_eval, and the workbench. Public asset dependency closures are resolved along validate_public_assets, preserving manifest-relative paths during copying; files with the same name in different bundles are distinguished by their identity within the official package. Automatic reading of undeclared adjacent files is prohibited.
3. Support endpoints declare accepted channels and representations, maximum inputs, and related protocols via configurable input adapters. Reuse existing OpenAI completions/responses compatible model calls. Actual capabilities are validated based on configuration and small requests. Specific extension formats for model APIs depend on the actual support of the configured endpoint.
4. Send RGB as ordered answer images. A small number of IMU/contact readings can be formed into JSON/numeric tables using frozen columns and units. Large sequences can be provided via attachments or controlled query tools explicitly supported by the endpoint. For point clouds, endpoints supporting native point set/file protocols transmit in the real format; if the template explicitly specifies a projection representation for vision-language models, generate fixed, reproducible public projections. Input representation affects evaluation conditions and result attribution. Any transformation must be predefined by the template.
5. Handle total request bytes and model input capacity separately, following existing file read limits. Use time windows and data pages selected by contract for paginated or sharded transmission. Field selection, point counts, frame counts, and compression/encoding must be reproducible. If model capabilities are insufficient, return specific missing items, such as unsupported required point set protocols, image counts, or tool response formats.
6. Add actual input manifests, image counts, channels, time windows, representations, request versions, and actual return statuses to existing response_{index} and model result records, recording responses accepted by the endpoint. Offline scoring, online closed-loop, and model failures are handled according to actual task execution results.

Note that S5 official server-side scoring is primarily executed by protocol_scores and answer_scoring, while reports contain more generic metric/score_predictions. New official benchmark evaluations should map from item_id to the corresponding entry points of frozen templates/protocols/scorers, maintaining traditional generic items/predictions and independent score.py. Currently, reports.py is copied as a portable score.py, and its standard library offline execution capability must be preserved. Server-side new adapters and numerical libraries use lazy loading, with dependency increments handled by official installation configurations.

### 6.5 Frontend In-Place Extension

S3 continues to display captured ground truth in the 'View Annotations' modal. Reuse object/time sliders from capture-evidence.js, layer switching from capture-layers.js, and answer image parsing from gallery.js.

- Switch between RGB, depth, distance, normals, instances, semantics, and validity bits on the same episode timeline, reading the corresponding IMU and contact state for the current tick.
- Point clouds support small-scale previews, coordinate axes, and current pose. Display original and preview point counts; official downloads and evaluation read frozen specifications.
- IMU displays tri-axial specific force/angular velocity curves, units, and time. Clicking events jumps to the corresponding image/sensor record. Contacts are listed by object pair and time with normal forces/contact points; missing captures display actual missing items.
- S4 centrally displays actual input image sets, ordered time markers, and public sensor data in the question modal; related images are displayed independently. Real interaction questions show public initial states, valid actions, and execution observations; the answer page displays recomputation/scoring steps based on actual authority.
- Avoid displaying private receipts, internal paths, and full large arrays directly outside cards. Fetch data according to permissions; frontend thumbnailing/resampling applies only to previews.

## 7. S1–S5 Batch Quality Inspection and Avoiding Duplicate Work

| Stage | Programmatic Batch Checks | Repair Granularity |
| --- | --- | --- |
| S1 | Executability of template evidence/action/scoring contracts, required capabilities and scenario supply, image and sensor input representation, instance quotas, and partitions. | Fix templates lacking clear requirements or real capabilities; freeze new contracts based on actual requests. |
| S2 | Real object geometry, collisions, joints, necessary viewpoints, dynamic conditions, following existing S2 acceptance criteria. | Locally fix objects and layouts missing targets/joints/camera positions. |
| S3 | Official jobs/owner/versions, alignment of time, calibration, key events, frames, and channels, independent entity/trajectory/decision conditions. Capture indices match templates and question groups. | Prioritize reusing existing qualified records; supplement missing images, event windows, or real episodes for missing physical actions. |
| S4 | Public input closure and order, source records and ground truth, hidden fields, template program computation and public solvability, physical success conditions, question groups, and quotas. | Regenerate necessary question stems, supplement missing attachments, or perform local binding. |
| S5 | Completeness of public packages, one-to-one authority correspondence, consistency of source/scoring versions with verified inputs, coverage and same-source limits/partitions, and adapter ability to actually consume necessary inputs. | Reuse previous unchanged passing receipts; process missing items individually and publish atomically. |

S5 continues to use existing `delivery_quality.replay/verify_public_binding/check_item/audit_delivery`, delivery_contract, and question_group_receipts. S1 template admission first performs success/failure and boundary regression; template program capabilities are evaluated at the source. Each question still undergoes deterministic validation; model spot-checks are limited to new rules, visual semantics, public solvability doubts, and high-risk anomalies. Reuse existing control questions and ablation procedures; only applicable templates need to prove that a specific image, time segment, or sensor channel has actual inference contribution.

Evidence validation within the same stage is reused based on file versions, template/protocol/oracle, official receipts, and necessary dependencies; only affected items are invalidated upon state changes or template modifications. Proceed when existing question groups are complete, continuing to use original shard offsets, independent source quotas, cross-state controls, and summary reconciliation. Long tasks in capture/evaluation follow original job state notifications; do not repeatedly prompt Qwen when only heartbeats occur or states remain unchanged.

## 8. Implementation Order and Scope of Changes

The following execution dependencies can be completed in parallel within a single development task; deployment will roll out by switching consumers for compatibility first, then enabling producers.

| Work Package | Primary Entry Points | Core Acceptance Criteria |
| --- | --- | --- |
| A. Trajectory Fixes and Static Graph Selection | Tests and regression for trajectory_samples, trajectory_collection, registered_episode_receipts; question_writing; public media parsing | Consistency between real sparse camera and body-only views, legacy data permissions, and actual answer images in UI/review/model |
| B. Unified Observation Contract and Read/Write | execution_support, planner, production_stages, production, question_writing, delivery_quality, reports, DSH public_artifacts | v1/v2 compatibility, public closure, real evaluation inputs, existing S5 and portable score.py |
| C. Event and Sensor History | tianshu worker/physics/gateway, trajectory_collection, registered_trajectory, trajectory_samples, capture_array read/write | Real physical events, synchronized ticks, history/snapshots, IMU/contact timing, and RGB-D point cloud regression |
| D. Real-World Scene Interaction | Deploy CPU interpreter, native import and control, physics_state, fleet_queue/scene_executor, protocol_scores, pipeline_interaction, template_review, model_eval | Native joint assets, legacy C81–83, independent closed loops, action recovery, success scoring |
| E. UI and S5 Reconciliation | Existing annotation/question popups, delivery_contract, question_group_receipts, workbench projections | Display of real state and public observations, readable complete deliverables, legacy UI usability |

The first two collection defects in A have been located via source code and fixtures; the other two historical test failures are fixed based on actual test causes. The public inputs in B determine the common read/write boundaries for S3–S5. C/D can proceed with small-scale trials independently, but must provide final receipts adhering to B's public contract. D first restores existing CPU template execution, then establishes a complete minimal closed loop for actual drawer/joint actions, adding grasp-and-place controls after verifying recovery. Each capability registers its actual availability status after passing small regressions; S1 selects tasks based on capability. Routine static operations do not require additional physical control or high-frequency sensing workflows.

### 8.1 Deployment

- All changes are applied to the official repository and its existing third-party adaptation source code, configurations, and tool contracts. Dependencies are configured according to the actual project/server runtime environment. Code and new assets are loaded via original deployment paths.
- First verify reader compatibility and existing functionality, loading the central backend and corresponding DSH conventions; then drain individual relevant workers one by one according to the actual service capacity of 242/243, swapping versions sequentially, and reading their real gateway/worker/schema and capability receipts. If devices are currently accepting orders, handle draining via the original scheduling mechanism.
- Existing sessions and production jobs are advanced by their owners using original tasks and artifacts per the original frozen contracts. Implementation and acceptance are completed via independent small test fixtures or authorized independent evaluation sessions; existing actual receipts are used read-only. New capabilities take effect from explicitly defined new contracts.
- For rollback, first stop dispatching new jobs for that capability, retain existing execution receipts, and revert to the original recoverable version. Readers must remain compatible with both old and new data to ensure new artifacts remain readable after rollback.
- Maintain original DSH entry points, workspace permissions, review modes, and scheduling mechanisms. Health checks verify dependencies and minimal execution receipts only for actually enabled capabilities; other tasks run independently.

## 9. Acceptance Matrix

First execute targeted program regressions, then focus on four minimal end-to-end receipts. Tests should reuse existing test assets and accepted real-world scenarios, avoiding repetition of the original thousand-question collection. The following are mandatory risk boundaries to cover.

| Scope | Use Case / Formal Entry | Pass Criteria |
| --- | --- | --- |
| Multi-image Legacy Features | Legacy retained_views, existing formal single/dual/triple-image, marked image assets | Same camera/frame, actual model images match declared answer images, legacy questions are readable and evaluable, related images do not mix into new contract actual inputs |
| Trajectory Registration | test_registered_episode_authority, test_native_trajectory_tool | Correct workspace and authorized legacy namespaces are readable, unauthorized access is rejected; author pre-checks and formal clearance checks are separately effective |
| Sparse/Sensor Trajectories | Fixed camera capture after movement without image sampling, body-only | Save true latest pose, formal sampling matrix is consistent, pure sensor collection can be registered |
| Key Events | Real rigid-body small scenes, pre/during/post-event, event out-of-frame, misalignment | Native state proves the event, answer frames correspond to the actual same tick, anomalies provide specific missing items |
| Point Clouds | Existing public calibration and known planes/geometry | Back-projection and re-projection, scale units, axis/pixel center consistency; distance map and axial depth formulas are each correct |
| IMU/Contact | Static support, free fall, known rotation, with/without actual reports | Direction, units, time, and source match physical receipts; preserve dormant/empty report semantics |
| Public Packages and Adapters | test_public_measurements_bundle, v1/v2 asset closures, simulated/actual model requests | Legacy packages and new pages are readable, models actually receive specified channels, time windows, and order; public inputs contain no private answers or implied unauthorized paths |
| Interactive Legacy Features | Original symbolic tasks and C81/C82/C83, pipeline_evaluate original action prefixes | Existing legal replays, success/failure, and scoring semantics are preserved; real CPU dependency initialization and physical receipts succeed |
| Real Scene Control | Accepted USD joints and standard rigid bodies, new independent sessions | Joint topology, objects, and cameras are maintained, controlled actions cause measurable real changes, models receive same-tick feedback |
| Closed-loop Idempotent Recovery | Duplicate sync numbers, conflicting different actions, network timeouts, exceptions before/after submission | Same action executed once, original job receipts are retrievable, unsubmitted steps continue based on verified real recoverable state |
| Formal Scoring | protocol_scores, answer_scoring, template_review, formal dataset package | Frozen versions, success predicates, and sources match, failure sequences yield correct results; legacy offline standard library score.py remains executable |
| Production Integrity | test_pipeline_stages, test_question_group_receipts, and existing stage audit/permission tests | Original plans and shards are readable, accepted data/quotas are maintained, complete groups advance first, formal S5 packages are complete |
| Dual-Machine Versioning and Performance | 242/243 real health receipts, minimal synchronized collection/interaction requests | Results on different machines under the same contract are within original tolerances, compatible with legacy read/write; only schedule resources required by tasks, legacy production remains available |

All four end-to-end acceptance tests are initiated from normal entry points and save formal files/receipts: static dual-image actual image delivery, temporal events and keyframes, real scene object manipulation and feedback, RGB/IMU/RGB-D point cloud/contact inputs for the same episode. Existing Qwen handles actual production; tests verify system functionality and native interfaces, without regenerating the original thousand questions. Pass status is recorded item-by-item in the production bottleneck remediation table. Runtime speed is measured by actual effective frames, collection reuse, physics steps, model request bytes, and qualified question group throughput; subsequent sampling and parallelism adjustments are based on empirical measurements.

## 10. Design Evidence and Status for This Iteration

This work is a read-only source code/actual capability audit and implementation documentation. The following baseline verifications have been completed.

- Multi-image, IMU, and contact capabilities of the online native API have been reviewed. Source code explicitly defines CPU OVPhysX dependencies and ideal IMU sources.
- The previous targeted regression passed 9 items for `native_trajectory_tool`, 15 items for `retained_views`, and 1 item for `public_measurements_bundle`. Two failures in `registered_episode_authority` were traced to differences in test fixtures and pre-check entry points, and have been specifically reproduced. The sparse camera pose issue was reproduced via in-memory replay of existing fixtures. The pure sensor trajectory field issue was confirmed via source code of the official entry point.
- The original job shard self-reported validation, online service capabilities, actual code implementation, and formal product acceptance represent different levels of evidence. The implementation plans listed in this table require modification and testing according to Section 9 before full availability can be confirmed.
- No functional changes or deployments for this design have been made yet. The contract names and fields added in this document are reference implementation proposals; implementation should align with existing source code naming and protocols. Specific thresholds, channels, and sampling budgets are determined by templates and user tasks.


## 11. Current Deployment and Targeted Acceptance

The central backend returns `production-benchmark-observations-v1`, while the DSH workbench and BenchForge presets return `four-benchmarks-v1`. Nodes 242 (`18609`) and 243 (`18500`, accessed via `19500` on 242) were drained and switched sequentially. Native interfaces on both sides report that joint control, image capture, and observations are available. Testing used only independent fixtures and their artifacts.

| Capability | Acceptance Evidence |
| --- | --- |
| Static Multi-Image | The evaluation HTTP receiver byte-for-byte verified the two publicly specified answer images and their order; original images remain accessible. |
| Temporal Multi-Image | Native PhysX displacement and region entry events on node 243 triggered at tick 2, generating real RGB-D at ticks 1, 2, and 4. The front-facing camera had 196 target pixels per frame, while the occluded camera had 0 pixels per frame; the acceptance program rejected the occluded camera. |
| Real Object Interaction | Both isolated sessions from normal submissions executed actual drawer joint actions, with displacement increasing from 0 to approximately 0.260 m; feedback frames aligned with ticks 0 and 80. Repeated actions returned the original receipt. The normal model evaluation loop verified actions, feedback, and scoring via an independent HTTP endpoint. |
| Actual Sensor Input | Each node had 55 ideal IMU samples, 110 per-tick contact reports, 1 RGB-D frame, and 773 colored 3D points. After formal packaging, original RGB, IMU, 288 lines of contact data, and point clouds were delivered via normal evaluation requests. The `qwen-local` configuration was authenticated via the model list; acceptance did not initiate Qwen inference. |

Real interaction currently supports single-DOF joint target control and waiting for fixed bases. Real-scene gripper grasp/release, general force control, and arbitrary constraint state recovery still require independent implementation and validation. Point clouds are derived from calibrated RGB-D back-projection; IMU data are ideal readings derived from PhysX state. Full S1–S5 original session data production is executed by the original owner.

The first DSH hot update exposed an incompatibility between `minimum` in parameter descriptions and the host schema dialect, causing the Web process to exit. Parameter descriptions were adjusted, and the Python execution side continues to validate positive integers. Node 3081 was restored using the original configuration, confirming that the original token authenticates and the stage release entry point remains readable. New targeted regressions cover parameter schema compilation for all evaluation tools.

## 12. Gripper, Rigid Body Control, and Action Continuation

- `benchforge.retained-interaction/v2` integrates with the existing model evaluation loop and formal scoring. The gripper establishes grasp constraints via real contact in accepted USDs, supporting constrained movement and release. Rigid bodies support constrained force application, linear velocity, and angular velocity control. Submission state records pose, velocity, grasp and constraints, physics tick, and controller version.
- Action receipts, session state, and the independent USD file corresponding to the action are committed in the same transaction. Image capture opens the corresponding USD based on the committed state version. Retries of the same action return the original receipt; conflicting requests are rejected, and the program continues to check if poses and frames belong to the same tick. Old sessions read via the original contract. New sessions are accepted by workers that actually declare the corresponding controller capabilities.
- 242 and 243 each use an isolated real USD fixture, invoking Qwen from the configuration via the official evaluation entry point. Both tests simulate disconnection after submitting the grasp request; resumption uses the same job ID, allowing Qwen to complete movement and release based on RGB and grasp state. Both were judged as passing by official scoring, with the target area stable for 59 ticks. Receipts are located at `.pytest_cache/retained-control-live/model-evaluation-5e19cac4/acceptance.json` and `.pytest_cache/retained-control-live/model-evaluation-7d3941b7/acceptance.json`.
- The 242 rigid body test applied 6 N to the fixture, returned a native force application receipt after disconnection, maintained a speed of approximately 0.30 m/s after waiting, then successfully set the linear velocity to 0.50 m/s and recorded angular velocity control. The receipt is located at `.pytest_cache/retained-control-live/18505-rigid-a1ef7854/acceptance.json`.
- This isolated acceptance test reuses the existing S1–S5 contracts and scoring rules. The verified recovery scope covers committed action boundaries, applicable to the gripper, rigid body, and existing single-DOF controller in this section. The original production job belongs to the original Qwen session.

## 13. Long-Horizon Scenario Tasks and Memory Evaluation

Long-horizon questions adopt the task, trajectory QA, and joint scoring format from the IE-Track paper. Each frozen `retained_interaction/v2` can declare `long_horizon`. The task graph specifies skills, dependencies, native actions, required skills, decision budget, and trajectory questions. S3 reuses accepted scenario revisions and native positive/negative control receipts, while S4 publishes skill names and budgets. Skill implementations, terminal conditions, and trajectory QA answers are stored server-side. The runtime provides initial clues only in the first round, subsequently providing the model's own notes, current observations, and the previous skill result. Evaluation is executed via `model_eval`, and S5 scoring is recomputed from committed receipts of the same task.

Skills are unlocked based on dependencies. Underlying actions submit commands, check grasp state, and generate new observations. If physical preconditions are not met, the system returns the blocking reason and current state, allowing the model to select other skills. Task success requires satisfying both required skills and native terminal conditions. Trajectory QA accuracy is calculated based on the number of correctly answered questions, and SRL is calculated as the proportion of tasks that are successful and have all trajectory questions answered correctly. Resumption uses the original evaluation directory and execution ID, recovering to the commit boundary via intent and native action receipts.

Dual-machine isolated acceptance uses the same USD fixture. Left and right controls have identical RGB files and physical states before the bifurcation, differing only in the initial assigned clues and server-side target areas. Qwen executes delivery to the left and right trays respectively. Another case verifies that when an empty gripper release is intercepted, Qwen selects normal delivery based on native feedback. All three cases simulate disconnection at the movement commit point, with reconnection reusing the original job ID. Each task succeeded, achieved 2/2 trajectory QA, and passed SRL, with objects stable for 59 ticks each. Acceptance records are located at `.pytest_cache/retained-control-live/model-evaluation-c64b1734/long-horizon-acceptance.json`, `.pytest_cache/retained-control-live/model-evaluation-c16c4d45/long-horizon-acceptance.json`, and `.pytest_cache/retained-control-live/model-evaluation-7810aa60/long-horizon-acceptance.json`.

242 The central service switches via the original scroll listener; `/runtime` now returns `benchforge.long-horizon/v1`. 243 Read the same source code and run isolated evaluations using the local Isaac instance. Current real-scenario tests cover single-gripper and single-target-object cases. The 220 items from the paper are used for evaluation format comparison and have not been fully migrated to Isaac. Isolated test cases use independent USD fixtures to validate the formal model evaluation and scoring entry points, reusing the existing production S1–S5 rules.
