"""Optional output selection; scene construction and physics remain unchanged."""


ADAPTIVE_RENDER_SIZES = (1024, 1536, 2048)
ADAPTIVE_RENDER_SPP = 1024
ADAPTIVE_SAMPLE_COUNTS = (32, 64, 128, ADAPTIVE_RENDER_SPP)


# Verify zero-based, non-duplicate camera indices and scene export toggles, returning the coverage of the current capture.
def capture_scope(program, options=None, *, use_program_sampling=True):
    options = {} if options is None else options
    if not isinstance(options, dict) or set(options) - {
            'view_indices', 'export_scene', 'frames', 'every', 'resolution_policy', 'view_resolutions',
            'view_samples', 'view_render_modes', 'rgb_denoise', 'rgb_source'}:
        raise ValueError('Unsupported capture_options fields')
    if 'rgb_source' in options and options['rgb_source'] not in ('native', 'threejs'):
        raise ValueError('capture_options.rgb_source must be native or threejs')
    count = len(program['cameras'])
    views = options.get('view_indices', list(range(count)))
    if not isinstance(views, list) or any(type(i) is not int or not 0 <= i < count for i in views) or len(set(views)) != len(views):
        raise ValueError('view_indices must contain distinct zero-based camera indices')
    export = options.get('export_scene', True)
    if type(export) is not bool:
        raise ValueError('export_scene must be a boolean')
    scope = {'view_indices': views, 'program_camera_count': count,
            'scene_export_requested': export,
            'full_scene_capture': len(views) == count and export}
    if 'rgb_source' in options:
        scope['rgb_source'] = options['rgb_source']
    if 'frames' in options or 'every' in options:
        frames, every = options.get('frames', []), options.get('every')
        if (not isinstance(frames, list) or len(frames) > 1200
                or any(type(step) is not int or not 1 <= step <= 1200 for step in frames)):
            raise ValueError('capture_options.frames accepts at most 1200 steps in 1..1200')
        if every is not None and (type(every) is not int or not 1 <= every <= 1200):
            raise ValueError('capture_options.every must be a step interval in 1..1200')
        if frames or every:
            if not views:
                raise ValueError('Process frames require a selected camera')
            scope['capture_frames'] = {'frames': sorted(set(frames)), 'every': every}
    policy = options.get('resolution_policy', 'fixed')
    if policy not in ('fixed', 'adaptive'):
        raise ValueError('resolution_policy must be fixed or adaptive')
    if policy == 'adaptive':
        if scope.get('capture_frames'):
            raise ValueError('Adaptive resolution requires settled camera views')
        scope['resolution_policy'] = policy
    if 'view_resolutions' in options:
        tiers = options['view_resolutions']
        if policy != 'adaptive' or not isinstance(tiers, dict):
            raise ValueError('view_resolutions requires an adaptive camera-index mapping')
        selected = {str(index) for index in views}
        if any(key not in selected or type(size) is not int or size not in ADAPTIVE_RENDER_SIZES
               for key, size in tiers.items()):
            raise ValueError('view_resolutions must map selected camera indices to 1024, 1536 or 2048')
        scope['view_resolutions'] = tiers
    if 'view_render_modes' in options:
        modes = options['view_render_modes']
        selected = {str(i) for i in views}
        if not isinstance(modes, dict) or any(
                key not in selected or mode not in ('hybrid', 'path_trace')
                for key, mode in modes.items()):
            raise ValueError('view_render_modes must map selected camera indices to hybrid or path_trace')
        if modes and scope.get('capture_frames'):
            raise ValueError('Per-view render modes require settled camera views')
        if modes:
            scope['view_render_modes'] = dict(modes)
    if 'view_samples' in options:
        samples = options['view_samples']
        if policy != 'adaptive' or not isinstance(samples, dict):
            raise ValueError('view_samples requires an adaptive camera-index mapping')
        selected = {str(index) for index in views}
        if any(key not in selected or type(count) is not int or count not in ADAPTIVE_SAMPLE_COUNTS
               for key, count in samples.items()):
            raise ValueError('view_samples must map selected cameras to 32, 64, 128 or 1024 samples')
        scope['view_samples'] = samples
    if 'rgb_denoise' in options:
        denoise = options['rgb_denoise']
        if policy != 'adaptive' or type(denoise) is not bool:
            raise ValueError('rgb_denoise requires adaptive capture and a boolean')
        scope['rgb_denoise'] = denoise
    if policy == 'adaptive' and use_program_sampling:
        environment = program.get('render_environment')
        program_samples = environment.get('samples_per_pixel') if isinstance(environment, dict) else None
        if type(program_samples) is int and program_samples in ADAPTIVE_SAMPLE_COUNTS[:-1]:
            # An explicit program tier works for clients without per-view controls.
            tiers = {str(index): program_samples for index in views}
            tiers.update(scope.get('view_samples', {}))
            scope['view_samples'] = tiers
            if any(count < ADAPTIVE_RENDER_SPP for count in tiers.values()):
                scope.setdefault('rgb_denoise', True)
    return scope


def adaptive_view_samples(scope):
    requested = scope.get('view_samples', {})
    return {index: requested.get(str(index), ADAPTIVE_RENDER_SPP)
            for index in scope['view_indices']}
