"""Small per-view checks shared by capture adapters and their consumers."""

from functools import lru_cache
import re

RGB_STD_MIN = 5.0
MIN_CLIPPED_FRACTION = .95
WHITE_PLATEAU_FRACTION = .50
EXPOSURE_SCHEMA = 'benchforge.rgb_exposure/v4'
TARGET_EXPOSURE_SCHEMA = 'benchforge.target_exposure/v2'
TARGET_MIN_PIXELS = 30
TARGET_NEAR_WHITE = .85
TARGET_PURE_WHITE = .50
TARGET_NEAR_BLACK = .95


def exposure_statistics(rgb, photometry=None):
    """Measure clipping in the saved 8-bit RGB image, using all three channels."""
    import numpy as np

    pixels = np.asarray(rgb)
    dark = float((pixels.max(axis=2) <= 8).mean())
    minimum = pixels.min(axis=2)
    bright = float((minimum >= 247).mean())
    white = float((minimum == 255).mean())
    above_white = (photometry or {}).get('pre_display_all_channels_above_white_fraction')
    if type(above_white) not in (int, float) or not 0 <= above_white <= 1:
        above_white = None
    std = float(pixels.std())
    clipping = None
    if std <= RGB_STD_MIN and dark >= MIN_CLIPPED_FRACTION:
        clipping = 'underexposed'
    else:
        # Denoising and display encoding can move a clipped plateau a few codes below 255.
        near_white_plateau = std <= RGB_STD_MIN and bright >= MIN_CLIPPED_FRACTION
        if ((white >= WHITE_PLATEAU_FRACTION or near_white_plateau)
                and (above_white is None or above_white >= WHITE_PLATEAU_FRACTION)):
            clipping = 'overexposed'
    return {'schema': EXPOSURE_SCHEMA, 'rgb_std': std, 'underexposed_fraction': dark,
            'overexposed_fraction': bright, 'pure_white_fraction': white,
            'pre_display_all_channels_above_white_fraction': above_white,
            'photometry_mode': (photometry or {}).get('mode'), 'reason': clipping}



def assess_target_exposure(rgb, instances, target_labels, *, photometry=None):
    """Measure severe target clipping separately from frame-wide exposure."""
    import numpy as np

    rgb = np.asarray(rgb)
    stats = exposure_statistics(rgb, photometry)
    if instances.shape != rgb.shape[:2] or instances.dtype.kind not in 'iu':
        raise ValueError('Exposure mask does not match the camera RGB')
    targets = []
    for obj, ids in target_labels.items():
        if not ids:
            continue
        mask = np.isin(instances, ids)
        values = rgb[mask]
        if len(values) < TARGET_MIN_PIXELS:
            continue
        darkest = values.min(axis=1)
        near_white = float((darkest >= 247).mean())
        pure_white = float((darkest == 255).mean())
        near_black = float((values.max(axis=1) <= 8).mean())
        detail = float(values.std())
        overflow = stats['pre_display_all_channels_above_white_fraction']
        bright = near_white >= TARGET_NEAR_WHITE and pure_white >= TARGET_PURE_WHITE and (
            overflow is None or overflow * instances.size >= TARGET_PURE_WHITE * len(values))
        dark = near_black >= TARGET_NEAR_BLACK and detail <= RGB_STD_MIN
        boundary = np.zeros(mask.shape, dtype=bool)
        boundary[1:, :] |= mask[:-1, :]
        boundary[:-1, :] |= mask[1:, :]
        boundary[:, 1:] |= mask[:, :-1]
        boundary[:, :-1] |= mask[:, 1:]
        outside = rgb[boundary & ~mask]
        edge_contrast = (float(np.max(np.abs(np.median(values, axis=0) - np.median(outside, axis=0))))
                         if outside.size else 0.)
        confirmed_overflow = bright and overflow is not None and edge_contrast < 12.
        indistinguishable = (bright or dark) and outside.size >= 12 and edge_contrast < 12.
        if bright or dark:
            targets.append({'object_id': obj, 'pixels': len(values), 'underexposed_fraction': near_black,
                            'overexposed_fraction': near_white, 'pure_white_fraction': pure_white,
                            'rgb_std': detail, 'edge_contrast': edge_contrast,
                            'blocking': bool(confirmed_overflow or indistinguishable), 'reason': 'target_overexposed' if bright else 'target_underexposed'})
    reasons = {row['reason'] for row in targets if row['blocking']}
    stats = evaluate_frame_exposure(stats, 0., int(np.any(instances)))
    reason = stats['reason'] or ('target_overexposed' if 'target_overexposed' in reasons else
                                 'target_underexposed' if 'target_underexposed' in reasons else None)
    return {**stats, 'target_exposure_schema': TARGET_EXPOSURE_SCHEMA, 'clipped_targets': targets, 'reason': reason}


@lru_cache(maxsize=128)
def _saved_exposure(path, version):
    """Memoize only scalar readings of historical PNGs across review and acceptance."""
    from PIL import Image

    with Image.open(path) as image:
        return exposure_statistics(image.convert('RGB'))


def captured_exposure(frame, capture):
    """Recheck historical RGB, including previously accepted high-contrast frames."""
    saved = (frame.get('quality') or {}).get('exposure') or {}
    if saved.get('schema') == EXPOSURE_SCHEMA:
        return saved
    quality = frame.get('quality') or {}
    frame_id = frame.get('frame_id', '')
    if not isinstance(frame_id, str) or not re.fullmatch(r'(?:view_[0-9]+|process_view_[0-9]+_step_[0-9]+)', frame_id):
        return None
    path = capture / (frame_id + '.png')
    if not path.is_file():
        return None
    stat = path.stat()
    checked = _saved_exposure(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns))
    return evaluate_frame_exposure(checked, quality.get('finite_depth_fraction', 0.),
                                    quality.get('visible_entity_count', 0))


def evaluate_frame_exposure(exposure, finite_fraction, count):
    # A flat surface can fill the image. Preserve the warning for the visual
    # reviewer if native depth or segmentation shows the intended geometry.
    reason = exposure['reason']
    overflow = exposure['pre_display_all_channels_above_white_fraction']
    confirmed = reason == 'overexposed' and overflow is not None and overflow >= WHITE_PLATEAU_FRACTION
    if reason and not confirmed and (finite_fraction > 0 or count):
        return {**exposure, 'diagnostic': reason, 'reason': None}
    return exposure


# Assess the quality of individual collection views based on RGB, depth, and object visibility statistics.
def assess_view(rgb, depth, objects, *, photometry=None):
    import numpy as np

    pixels, depth_values = np.asarray(rgb), np.asarray(depth)
    exposure = exposure_statistics(pixels, photometry) if pixels.size else None
    rgb_std = exposure['rgb_std'] if exposure else 0.0
    finite = np.isfinite(depth_values) & (depth_values > 0)
    finite_fraction = float(finite.mean()) if finite.size else 0.0
    count = len(objects)
    if exposure:
        exposure = evaluate_frame_exposure(exposure, finite_fraction, count)
    reasons = []
    if rgb_std <= RGB_STD_MIN and (not pixels.size or not finite.any() and count < 1):
        reasons.append('rgb_low_variance')
    if exposure and exposure['reason']:
        reasons.append(exposure['reason'])
    if not finite.any() and count < 1:
        reasons.append('insufficient_finite_depth')
    if count < 1 and not finite.any() and rgb_std <= RGB_STD_MIN:
        reasons.append('no_visible_entities')
    return {'passed': not reasons, 'rgb_std': rgb_std,
            'exposure': exposure, 'finite_depth_fraction': finite_fraction, 'visible_entity_count': count,
            'reasons': reasons, 'diagnostics': {
                'rgb_low_variance': rgb_std <= RGB_STD_MIN,
                'insufficient_finite_depth': finite_fraction < .05,
                'no_visible_entities': count < 1,
            }, 'thresholds': {'rgb_std_min': RGB_STD_MIN,
                'pure_white_fraction_min': WHITE_PLATEAU_FRACTION,
                'finite_depth_fraction_min': .05, 'visible_entity_count_min': 1}}
