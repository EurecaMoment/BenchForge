"""Model-readable tool usage joined with the simulator's live public discovery."""


# Generate invocation guidance combined with the real-time capability catalog, maintaining real-time mode authority and distinguishing capability discovery from execution acceptance.
def usage(capabilities, catalog, *, operation=None, feature_id=None):
    """Keep live schemas authoritative and distinguish discovery from acceptance."""
    operations = capabilities.get('capabilities', [])
    availability = {row['name']: row.get('availability', 'UNVERIFIED') for row in operations}
    features = [feature for domain in catalog.get('domains', [])
                for feature in domain.get('features', [])]
    if operation:
        operations = [row for row in operations if row['name'] == operation]
    if feature_id:
        features = [row for row in features if row['id'] == feature_id]
    guide = {
        'schema': 'benchforge.isaac-sim-guide/v1',
        'service': 'isaacsim_rpc.v1.SimulationService',
        'workspace_operations': {
            'benchforge.capture_views': {
                'description': 'Render fresh cameras of an authorized, settled scene revision with the configured renderer. A pending result returns native job IDs and resume arguments. Use those arguments to publish verified camera ZIPs when ready. '
                               'For static S3 candidates add request.s3_collection={template_id, split, views_per_item:1}. '
                               'Use the planned number of views per item in camera list order. The completed result '
                               'returns s3_collection.evidence for preflight. A repeated pose can reuse an earlier frame.',
                'action': 'invoke', 'feature_id': 'benchforge.capture_views',
                'request': {'task_id': '<source task ID>', 'revision': 0,
                            'cameras': [{'id': 'front', 'position': [2, 0, 1.5], 'target': [0, 0, 0.5]}]},
            },
            'benchforge.open_scene': {
                'description': 'Open a fresh native session from an accepted scene revision owned by this conversation. '
                               'Set placement=sensor_history to use intra-step sensor sampling.',
                'action': 'invoke', 'feature_id': 'benchforge.open_scene',
                'request': {'task_id': '<accepted task ID>', 'revision': 0},
            },
            'benchforge.prepare_trajectory_batch': {
                'body_preview': 'For fixed-camera body motion, request={body_preview:{candidates:[{task_id, revision}], '
                                'batch_size:4, offset:0, references:true}}. Use references:false for a single mover. '
                                'Review drafts before launch. Resume the same routes to obtain body_collection.',
                'description': 'Prepare up to eight independent accepted worlds in the current original conversation. Each route holds request_id, workspace plan_path, and optional camera mount_path. The service opens the original scene, submits the declared native mounting job, verifies actual receipts, binds the trajectory plan and schedules native capture. Reuse the identical batch to resume any preparation_pending worlds. All ready routes continue under their original request IDs.',
                'action': 'invoke', 'feature_id': 'benchforge.prepare_trajectory_batch',
            },
            'benchforge.collect_trajectories': {
                'description': 'Submit a coherent trajectory plan to the Host using a stable request_id. '
                               'Before opening worlds, check up to eight drafts in one request with '
                               '{routes:[{request_id, plan_path}], validate_only:true}, or {plan_path, validate_only:true} '
                               'for a single plan. Launch the eligible routes from the preview. '
                               'For production in DSH pass request={plan_path, background:true} for a prompt checkpoint receipt. '
                               'DSH tracks RUNNING checkpoints in the background. '
                               'Continue independent work and use the terminal notification to retrieve the registered episode. '
                               'An exact compatible request on the same owned import returns the existing request_id; use the returned ID to resume. '
                               'Use one fresh owned import per independent plan and keep its world open. '
                               'For camera-only tracks omit body_path. For relative-body measurements, add explicit reference_body_paths to the track; all body paths are requested from the same native physics step and world observation. For each stationary dynamic reference, supply a clearance.parked_paths object with path (absolute imported /World/ prim) and radius_m (positive, covering the frozen horizontal bounds). New sensor benchmark plans bind every channel, including RGB-D, to the same movable embodied camera carrier. Mount the camera under an enabled dynamic or kinematic-controlled rigid body using scene.edit mount_camera. Read scene.inspect sensor_mount to confirm carrier_motion and use its camera_mounts path and carrier body_path. Pass sensor_mount_contract from the frozen plan to collect_trajectories or register_trajectory. The carrier may be stationary at an observation. A separate event subject can be observed without using it as the sensor carrier.',
                'action': 'invoke', 'feature_id': 'benchforge.collect_trajectories',
                'request': {'task_id': '<accepted task ID>', 'revision': 0, 'import_job_id': '<asset.import job ID>',
                            'tracks': [{'camera_path': '<camera prim>', 'body_path': '<rigid body prim>'}],
                            'samples': ['<one list of {path, translation, optional rotation_deg} transforms per sample; '
                                        'a translation-only camera move retains its current orientation. For object lifecycle tasks, start '
                                        'with world.observe(inventory=true). Submit scene.edit object_presence with the native '
                                        'object path and present boolean, then cite its job as lifecycle_edit in the next sample.'],
                            'physics': {'steps': 8, 'dt': 0.02}, 'capture': {
                                'size': 640, 'spp': 8, 'render_mode': 'hybrid'},
                            'clearance': {'bounds': {'x': ['<min x>', '<max x>'], 'y': ['<min y>', '<max y>']},
                                          'margin_m': 0.05, 'body_radius_m': 0., 'camera_radius_m': 0.05,
                                          'parked_paths': [], 'static_obstacles': []}},
            },
            'symbolic_navigation': {
                'description': 'For an approved seeded grid, use collect_trajectories with validate_only=true '
                               'and navigation_preview={template_id,grid_preview:{seed,budget}}. Inside grid_preview '
                               'add category (marker, vessel or block) for C77-T01 or original history_cue for C77-T03. '
                               'For C77-T02 add task_id and revision beside template_id to check accepted initial '
                               'and goal pixels. Verify scene correspondence and bind parameters and provenance.derivation '
                               'from the preview with the accepted observation. Physical evidence requires native execution.',
            },
            'navigation_batch': {
                'description': 'Use S3 completion.dispatch_batch to discover and launch the remaining routes '
                               'together via benchforge.prepare_trajectory_batch with request.navigation_preview. '
                               'Use collect_all for a batch JSONL and bind [s3_collection.evidence] to its step. '
                               'For inspection first set navigation_preview={template_id,discover:true,'
                               'candidates:[{task_id,revision}],batch_size:4} under validate_only=true. For parallel routes submit launch_all '
                               'then collect_all for incremental results. Keep each request_id. For C77-T03 HISTORY_REGISTERED '
                               'submit the returned second launch and collect for real independent return visits. '
                               'To replay existing authorized recordings use request={navigation_batch:{template_id,'
                               'routes:[{replay_navigation:{task_id,revision,native_episode_id,category}}]}}. '
                               'Supply action_sample_ends for corrections and prior for T03. Submit only '
                               's3_collection.evidence; a camera view cannot replace the measured decision sequence.',
            },
            'category_navigation': {
                'description': 'For native C77-T01 call collect_trajectories with request={validate_only:true, '
                               'navigation_preview:{task_id, revision, discover:true}} to find a draft. '
                               'Pass discovery.next_preview as navigation_preview for the next route. '
                               'To recover a completed authorized recording use request={replay_navigation:'
                               '{task_id,revision,native_episode_id,category}}. Include original action_sample_ends '
                               'inside replay_navigation for corrected moves. Check s3_collection before submitting. '
                               'For native C77-T02 use the returned image_goal_replay on an independent route. '
                               'Only the initial and pre-STOP target RGBs are public. For C77-T03 record an earlier '
                               'route crossing two accepted regions, reset and repeat to the same place. Set '
                               'replay_navigation.template_id=C77-T03 and add prior={native_episode_id,category} '
                               'with its action_sample_ends if corrected. Use the returned observation_inputs in S4. '
                               'To plan with explicit paths use request={validate_only:true, '
                               'navigation_preview:{task_id, revision, body_path, category}}. The accepted geometry '
                               'provides a candidate shortest route, not a motion receipt. Use its navigation and '
                               'physics fields in the saved plan. Add camera_path, camera_offset_m=[x,y,z] in world metres '
                               'and optional rotation_deg=[x,y,z] to navigation_preview for a plan_path with checked '
                               'camera sweeps (last pose 5 cm higher at STOP). Review the draft before launching '
                               'benchforge.prepare_trajectory_batch. Resume collect_trajectories with the route '
                               'request_id to retrieve s3_collection after native registration. '
                               'Choose one accepted dynamic body and one camera in the same track. Supply the '
                               'shortest certified cardinal path (at least eight moves), followed by STOP. '
                               'Set budget to path length + 2. Provide one initial sample and one per action. '
                               'Each sample is a list containing one camera transform only, moving the camera '
                               'at least 0.01 m even for STOP. Physics executes the body commands. '
                               'Capture every sample with annotations. Validate the saved plan before launch.',
                'physics': {'steps': 40, 'dt': 0.02, 'contacts': True},
            },
            'independent_camera_observation_sequence': {
                'description': 'Only for non-embodied history questions C72, C73 and C76. Set camera_observation_sequence=true in collect_trajectories. Each sample explicitly edits authored, unmounted camera poses and captures the exact native physics tick; optional body_path/reference_body_paths are passive native measurements. Do not use navigation, world/body edits, contact/IMU sensor capture or mounted carriers. The accepted source envelope and native transforms are verified, and the episode is marked physical_route_certified=false. Use this sequence for independent historical observation viewpoints, never to establish collision-free execution or a physical route.',
                'plan_fields': {'camera_observation_sequence': True,
                    'clearance': {'bounds': {'x': ['minimum x', 'maximum x'], 'y': ['minimum y', 'maximum y']},
                                  'margin_m': 0., 'body_radius_m': 0., 'camera_radius_m': 0.,
                                  'parked_paths': [], 'static_obstacles': []}},
            },
            'critical_event_evidence': {
                'description': 'Add event to a collect_trajectories plan for body_displacement, body_speed, body_region or contact. For a paired contact use other_path and phase=contact or separation. Use normal_force_n in N and integrate force over the native tick duration for N·s. '
                               'Use physics.steps=1 and bind subject_path to the actual event body, independently of the camera carrier. '
                               'For body_region use region_world_m with min/max XYZ in meters. '
                               'Enable physics.contacts for contact. The first qualifying tick is the event onset. '
                               'Capture before, event and after at exact native ticks, and use the registered event '
                               'observation job and view IDs in the item media provenance. '
                               'Declare the matching contract under S1 inputs.observation_requirements[template_id].event '
                               'with subject_role naming a template parameter in place of subject_path.',
                'plan_fields': {
                    'event': {'kind': 'body_displacement', 'subject_path': '<tracked native body prim>',
                              'threshold_m': 0.1, 'minimum_duration_ticks': 2,
                              'window': {'before_ticks': 1, 'after_ticks': 3},
                              'observations': [{'role': 'before', 'channels': ['rgb']},
                                               {'role': 'after', 'channels': ['rgb', 'depth_m']}],
                              'visibility': {'check': 'sufficient_visible_pixels', 'minimum_pixels': 20,
                                             'roles': ['before', 'after']}},
                },
            },
            'public_sensor_evidence': {
                'description': 'In a collect_trajectories plan, request public_sensors for the channels needed by the item. '
                               'Use the returned manifest and numeric page paths as evidence assets and bind '
                               'provenance.native_episode_id to the returned episode. Put the manifest asset index in '
                               'question_spec.observation_inputs with representation=sensor_table or a configured file format. '
                               'Open with placement=sensor_history and use physics.sensor_history to sample within each native step job. '
                               'Omit the history field for last-tick snapshots.',
                'plan_fields': {
                    'physics': {'steps': 8, 'dt': 0.005, 'contacts': True, 'sensor_history': {'imu': 2, 'contacts': 1}},
                    'public_sensors': {
                        'imu': True, 'contact': {'object_labels': {'<tracked body prim>': 'object',
                                                                   '<contact counterpart prim>': 'surface'}},
                        'rgbd_point_cloud': {'depth_kind': 'axial_depth', 'include_rgb': True},
                    },
                },
            },
            'benchforge.sync_jobs': {
                'description': 'Refresh up to 256 owned Isaac jobs with compact output. Complete receipts stay on the Host.',
                'action': 'invoke', 'feature_id': 'benchforge.sync_jobs',
                'request': {'job_ids': ['<native job ID>']},
            },
            'benchforge.register_trajectories': {
                'description': 'Register 1 to 32 existing tracks from the same import and accepted revision. Each '
                               'request uses the register_trajectory format. Returns one compact receipt per track.',
                'action': 'invoke', 'feature_id': 'benchforge.register_trajectories',
                'request': {'requests_path': '<workspace JSON file with a requests array>'},
            },
            'benchforge.register_trajectory': {
                'description': 'Register a recorded camera trajectory from completed native jobs in this conversation. '
                               'Supply 2 to 64 samples in native tick order. Each sample references the jobs that '
                               'edited the camera, advanced physics, observed the world and captured that tick. '
                               'When a separate scene.edit moved the measured body before the step, include its '
                               'job ID as body_edit in the corresponding sample. For a combined edit or '
                               'multi-camera capture, include camera_path. Add body_path when measuring a native rigid body; add reference_body_paths for extra bodies present in both same-tick native readouts.',
                'action': 'invoke', 'feature_id': 'benchforge.register_trajectory',
                'request': {'task_id': '<accepted task ID>', 'revision': 0, 'import_job_id': '<asset.import job ID>',
                            'samples': [{'camera_edit': f'<scene.edit job {n}>', 'physics_step': f'<physics.step job {n}>',
                                         'state_observation': f'<world.observe job {n}>', 'sensor_capture': f'<scene.capture job {n}>'}
                                        for n in range(1, 4)]},
            },
        },
        'capability_source': 'Live GetCapabilities and GetApiCatalog responses; no repository inspection',
        'retained_scene_recording': {
            'operation_availability': {
                name: availability.get('extension.' + name, 'ABSENT')
                for name in ('asset.import', 'scene.inspect', 'scene.edit', 'physics.step',
                             'world.observe', 'scene.capture')},
            'start': 'Check each required operation and its live schema. For an accepted scene, invoke '
                     'benchforge.open_scene with request={task_id, revision}. Wait for the import job to succeed, '
                     'keep its new owned session open, and inspect its Camera and rigid body prim paths. '
                     'Record the source revision and import job. The imported session has its own clock.',
            'sample': 'Use benchforge.collect_trajectories for the full sample count, steps and dt in the accepted '
                      'plan. The Host applies edits, steps physics, records observations and captures RGB and '
                      'annotations at each native tick. For manual recording, use cameras=[camera_prim] and '
                      'annotations=true, capture immediately after the physics step, then observe the same tick. '
                      'Keep the original native job IDs, including any separate body edit.',
            'resume': 'After a service repair, resume a checkpointed batch with its original request_id. '
                      'For older manually submitted work, sync_jobs and register_trajectories can reuse complete '
                      'native job sequences. If a world was closed before its sequence was complete, reopen the '
                      'accepted scene revision for that unfinished sequence. A capture precondition failure '
                      'is a service or scene diagnostic. Keep the planned sample count and physics clock, '
                      'and report the failed job and tick when the diagnostic persists.',
            'static': 'capture_views uses camera_views on a settled, closed source. All views share its retained '
                      'tick. Count distinct native ticks for temporal coverage. Submit evidence for S3 validation.',
            'register': 'collect_trajectories registers completed tracks itself. For manually captured tracks, '
                        'call register_trajectory with the existing import and per-tick job IDs. '
                        'Set provenance.native_episode_id to the returned episode ID. For each public trajectory '
                        'image, use the certified RGB and put its batch_id, job_id and view_id from episodes.frames '
                        'in the corresponding provenance.retained_frames slot. S3 resolves these receipts on the '
                        'same accepted scene revision, including episodes registered after S2. Resume the same run '
                        'with s3_preflight_only and the updated evidence JSONL.',
        },
        'rules': [
            'Use public capability and catalog responses to select operations. Do not inspect Git, '
            'deployment directories or internal service ports to infer runtime support.',
            'AVAILABLE describes current routing/readiness, not acceptance of this task. UNVERIFIED '
            'and PARTIAL require checking the stated scope; UNAVAILABLE/UNSUPPORTED are not promises.',
            'Use the exact published parameter_schema or request_schema. A schema without properties '
            'does not document its fields: do not infer either support or rejection from missing properties.',
            'An extension capability name starts with extension.; the submit action uses the suffix in '
            'request.extension.operation. The invoke action takes a catalog feature id, not an operation name.',
            'Submit/invoke return accepted work. Observe the same job until SUCCEEDED, then download '
            'its manifest artifacts. Failure and timeout are not completed work or accepted data.',
            'Retain request_id and payload when recovering a lost submission reply. A changed payload '
            'needs a new request_id. wait never resubmits; cancellation needs service confirmation.',
            'Session identifiers belong to the operation family that created them. Do not reuse an '
            'identifier across unrelated scene/robot/world backends without an explicit service contract.',
            'In this conversation, host ownership policy also applies: classic global-world operations '
            'are unavailable through the scoped tool. Use a published retained-session operation; '
            'adding a session_id to an unrelated global feature does not create an isolated route. '
            'Asset-only import_robot/convert_asset features do not require a world.',
            'Refresh discovery after a service change. A sessions.* feature can invoke its published '
            'task_field; PARTIAL alone does not mean the route is absent. Preserve any extended. '
            'prefix shown in the live capability name and use a session created in that family.',
            'Keep task code and uploads in this conversation workspace. Use returned source_path, '
            'asset_id, relative_path and job_id verbatim. Stage and quality reviews still apply.',
            'To reuse a USD asset in SceneProgram, upload the workspace file and use kind=native '
            'with native_asset containing the returned asset_id/relative_path, source size and up axis. '
            'Do not edit source catalogs or deployment asset directories. Native import preserves the '
            'source representation; verify articulation and controller support from actual service evidence.',
            'For a constant USD display color, author color3f[] primvars:displayColor = [(r, g, b)] '
            '(interpolation = "constant"). When upload reports usd_display_color_scalar, keep the '
            'original RGB in this array form, upload and import the corrected layer, then verify scene.capture.',
        ],
        'actions': {
            'guide': 'Read this guide and live summaries; operation or feature_id selects full live details.',
            'capabilities': 'GetCapabilities: current operations, availability, scope and published parameter schemas.',
            'catalog': 'GetApiCatalog: feature ids, support, availability and request schemas; filter with feature_id.',
            'assets': 'ListAssets: uploaded asset identities and their relative paths.',
            'upload': 'Upload a workspace file. Omit asset_id on the first upload and reuse the returned handle '
                      'for additional bundle files. For an unchanged accepted capture/scene.usdz with native '
                      'MDL materials, copy it with benchforge_scene_evidence and supply request={task_id, revision}.',
            'open_scene': 'Import the certified export for request={task_id, revision} into a new owned session.',
            'submit': 'SubmitJob.native_task carries the native task. Put request_id at the tool request root.',
            'invoke': 'SubmitJob.native_feature carries the live catalog feature_id and its arguments.',
            'status': 'Read a job in this conversation. Completed capture_views jobs use their saved native '
                      'receipt. Supply the capture operation_id to look up an older capture directly.',
            'wait': 'WatchJob/GetJob: observe job_id for timeout_seconds in (0, 60], without resubmission.',
            'cancel': 'CancelJob: a running GPU job can refuse cancellation; inspect the returned state.',
            'download': 'DownloadArtifact: only SUCCEEDED job-manifest artifacts are copied into this workspace.',
            'collect_trajectories': 'Advance a checkpointed trajectory plan with a stable request_id.',
            'sync_jobs': 'Refresh existing native job IDs in one call without returning sensor payloads.',
            'register_trajectories': 'Register existing tracks in one call with compact episode receipts.',
            'register_trajectory': 'Register completed moving-camera job references, preserving the accepted task '
                                   'and revision. Use the request example in workspace_operations.',
        },
        'example_note': 'Placeholders must be replaced with returned identities and the selected live schema. '
                        'Empty argument objects below are structural templates, not ready-to-submit requests.',
        'examples': [
            {'action': 'guide'},
            {'action': 'guide', 'operation': 'extension.asset.import'},
            {'action': 'catalog', 'feature_id': '<id returned by catalog>'},
            {'action': 'upload', 'source_path': 'tasks/example/scene.usda'},
            {'action': 'submit', 'request_id': '<stable identity for this payload>',
             'request': {'extension': {'operation': '<published operation without extension.>',
                                       'arguments': {}}}},
            {'action': 'invoke', 'feature_id': '<id returned by catalog>',
             'request': {}},
            {'action': 'wait', 'job_id': '<returned job_id>', 'timeout_seconds': 30},
            {'action': 'download', 'job_id': '<succeeded job_id>'},
        ],
        'live': {
            'api_version': capabilities.get('api_version'),
            'operations': operations if operation else [
                {key: row[key] for key in ('name', 'availability', 'scope', 'reason') if key in row}
                for row in operations],
            'features': features if feature_id else [],
            'feature_domains': [] if feature_id else [
                {'id': domain['id'], 'title': domain.get('title', ''),
                 'feature_count': len(domain.get('features', []))} for domain in catalog.get('domains', [])],
        },
    }

    if operation and not operations:
        raise ValueError('Operation is absent from the live Isaac Sim capabilities. '
                         'Use action=guide without filters for the available operation names. '
                         'For workspace actions use action=guide with feature_id from '
                         + ', '.join(guide['workspace_operations']))
    if feature_id in guide['workspace_operations']:
        guide['workspace_operations'] = {feature_id: guide['workspace_operations'][feature_id]}
    elif feature_id and not features:
        raise ValueError('Feature is absent from the live Isaac Sim catalog. '
                         'Use action=catalog to discover feature IDs or action=guide without filters '
                         'for workspace actions.')
    return guide
