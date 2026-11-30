"""Model-readable tool usage joined with the simulator's live public discovery."""


# 结合实时能力目录生成调用指引，保持实时模式权威并区分发现能力与执行验收。
def usage(capabilities, catalog, *, operation=None, feature_id=None):
    """Keep live schemas authoritative and distinguish discovery from acceptance."""
    operations = capabilities.get('capabilities', [])
    availability = {row['name']: row.get('availability', 'UNVERIFIED') for row in operations}
    features = [feature for domain in catalog.get('domains', [])
                for feature in domain.get('features', [])]
    if operation:
        operations = [row for row in operations if row['name'] == operation]
        if not operations:
            raise ValueError('Operation is absent from the live Isaac Sim capabilities')
    if feature_id:
        features = [row for row in features if row['id'] == feature_id]
        if not features:
            raise ValueError('Feature is absent from the live Isaac Sim catalog')
    return {
        'schema': 'benchforge.isaac-sim-guide/v1',
        'service': 'isaacsim_rpc.v1.SimulationService',
        'workspace_operations': {
            'benchforge.capture_views': {
                'description': 'Render fresh cameras of an owned, settled scene revision. One call publishes each camera ZIP in the conversation workspace.',
                'action': 'invoke', 'feature_id': 'benchforge.capture_views',
                'request': {'task_id': '<source task ID>', 'revision': 0,
                            'cameras': [{'id': 'front', 'position': [2, 0, 1.5], 'target': [0, 0, 0.5]}]},
            },
            'benchforge.register_trajectory': {
                'description': 'Register a recorded camera trajectory from completed native jobs in this conversation. '
                               'Supply 3 to 64 samples in native tick order. Each sample references the jobs that '
                               'edited the camera, advanced physics, observed the world and captured that tick.',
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
            'start': 'Check each required operation and its live schema. For an accepted scene, upload its '
                     'unchanged scene.usdz with request={task_id, revision}. Import the returned asset handle '
                     'without fix_base, keep the new owned session open, and inspect its Camera prim paths. '
                     'Record the source revision and import job. The imported session has its own clock.',
            'sample': 'For a moving camera, edit its authored prim before stepping. In the same open session, '
                      'run physics.step at the plan dt, then world.observe and scene.capture with cameras=[camera_prim] '
                      'and annotations=true. Wait for each job to succeed before the next step. For a five-sample '
                      'plan, repeat at five increasing native ticks. Match body states, RGB-D, instances and '
                      'calibration by session, tick and frame ID. Keep the job IDs and downloaded artifacts.',
            'static': 'capture_views uses camera_views on a settled, closed source. All views share its retained '
                      'tick. Count distinct native ticks for temporal coverage. Submit evidence for S3 validation.',
            'register': 'After recording and before annotating or building S3 candidates, call register_trajectory '
                        'with the existing import and per-tick job IDs. If registration rejects a reference, '
                        'resolve its diagnostic first. Set provenance.native_episode_id to the returned episode.id. '
                        'For each public trajectory image, use the original RGB and put its batch_id (episode.id), '
                        'job_id and view_id from episode.frames in the corresponding provenance.retained_frames slot.',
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
            'submit': 'SubmitJob.native_task carries the native task. Put request_id at the tool request root.',
            'invoke': 'SubmitJob.native_feature carries the live catalog feature_id and its arguments.',
            'status': 'Read a job in this conversation. Completed capture_views jobs use their saved native '
                      'receipt. Supply the capture operation_id to look up an older capture directly.',
            'wait': 'WatchJob/GetJob: observe job_id for timeout_seconds in (0, 60], without resubmission.',
            'cancel': 'CancelJob: a running GPU job can refuse cancellation; inspect the returned state.',
            'download': 'DownloadArtifact: only SUCCEEDED job-manifest artifacts are copied into this workspace.',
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
