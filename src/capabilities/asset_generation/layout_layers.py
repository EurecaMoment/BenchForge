"""Identify sketch instances and reveal partially occluded assets without moving the layout camera."""
import json
import math
from pathlib import Path

from PIL import Image, ImageChops

from capabilities.asset_generation.generation import generation_defaults
from service_access.openai_client import completion
from service_access.progress import record_progress
from storage.files import write_json


MAX_LAYERS = 5


def normalized_inventory_boxes(rows):
    """Accept a whole inventory on the VLM's integer 0..1000 grid."""
    boxes = [row.get('box') if isinstance(row, dict) else None for row in rows]
    if not boxes or not all(isinstance(box, list) and len(box) == 4
                            and all(type(v) is int and 0 <= v <= 1000 for v in box)
                            and max(box) > 1 for box in boxes):
        return rows
    # A full-extent edge distinguishes the normalized grid from arbitrary pixel boxes.
    if not any(1000 in box for box in boxes):
        return rows
    return [{**row, 'box': [v / 1000 for v in row['box']]} for row in rows]


def sketch_inventory(image, hints, description, directory, stop, context, model):
    """Inspect the actual image once. Repeated instances receive distinct IDs and boxes."""
    prompt = (
        'Inspect the attached scene reference. Inventory every identifiable visible instance, including partly '
        'occluded objects and fixed structure. Do not add unseen objects from the brief. Return JSON '
        '{"objects":[{"object_id":"unique_ascii_id","label":"short English noun","box":[left,top,right,bottom],'
        '"occluded_by":["another_visible_id"],"support":"ground or visible support ID","dynamic":true,'
        '"mass_kg":2.0,"static_friction":0.5,"dynamic_friction":0.4,"restitution":0.05,'
        '"longest_dimension_range_m":null}]}. '
        'Set box_scale to 1 when coordinates are normalized fractions or 1000 when using integer coordinates on a 0..1000 grid, as a top-level field. Boxes cover visible evidence in normalized 0..1 image coordinates. Give each instance a separate row, '
        'including identical chairs. Use separate IDs for independent props; merge integral parts such as handles '
        'or attached upholstery into their parent unless separately needed by the task. Use plain class labels '
        'such as floor, wall and sky for background surfaces. Identify dynamic support and material '
        'properties for the whole object. occluded_by lists ONLY foreground objects that hide enough of this instance '
        'to prevent a usable reconstruction. A minor overlap can be treated as complete. '
        'Set dynamic for realistically movable props, fixed for installed structure. Mass and contact parameters '
        'are approximate physical priors. For a recognizable object with a familiar real-world scale, give '
        'a broad [minimum,maximum] in meters for the longest dimension of the WHOLE object, including '
        'parts outside the frame. Leave it null for unknown scale, architecture or ambiguous miniatures. '
        'Prefer any size specified by the brief. Reuse matching IDs from the optional hints. Mark requires_articulation '
        'only if the task calls for active joints. Scene brief: ' + description[:5000] +
        '\nOptional hints: ' + json.dumps(hints, ensure_ascii=False))
    response = completion(prompt, directory / 'inventory_model', [image], 8000, stop=stop,
                          context=context, model=model, bounded_review=True)
    rows = response.get('objects') if isinstance(response, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError('Sketch inventory needs visible objects from the selected vision model')
    scale = response.get('box_scale', 1)
    if scale not in (1, 1000):
        raise ValueError('Unsupported sketch coordinate scale')
    if scale == 1:
        rows = normalized_inventory_boxes(rows)
    hint_by_id = {h['object_id']: h for h in hints}
    objects = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get('object_id'), str) or not isinstance(row.get('label'), str):
            raise ValueError('Sketch inventory entries need an object_id and a label')
        identity = row['object_id']
        box = row.get('box')
        if scale == 1000 and isinstance(box, list) and all(type(v) in (float, int) for v in box):
            box = [v / scale for v in box]
            row = {**row, 'box': box}
        if (not isinstance(box, list) or len(box) != 4 or
                not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1 for v in box) or
                not (box[0] < box[2] and box[1] < box[3])):
            raise ValueError(f'Invalid normalized sketch box for {identity}')
        if identity in seen:
            raise ValueError(f'Duplicate sketch instance {identity}')
        seen.add(identity)
        hint = hint_by_id.get(identity, {})
        objects.append({**row, 'count': 1, 'segmentation_prompt': row.get('segmentation_prompt') or row['label'],
                        'requires_articulation': hint.get('requires_articulation', row.get('requires_articulation', False)),
                        'seed': hint['seed'] if 'seed' in hint else None})
    for row in objects:
        edges = row.get('occluded_by', [])
        if not isinstance(edges, list) or any(not isinstance(edge, str) for edge in edges):
            raise ValueError('Sketch occluded_by must list visible instance IDs')
        row['occluded_by'] = [edge for edge in dict.fromkeys(edges) if edge in seen and edge != row['object_id']]
        if row['seed'] is None:
            row.pop('seed')
    return objects


def image_instances(items, size):
    width, height = size
    return [{'id': item['object_id'], 'label': item['label'], 'segmentation_prompt': item['segmentation_prompt'],
             'box': [v * side for v, side in zip(item['box'], (width, height, width, height))]}
            for item in items]


def _visible_mask(path):
    with Image.open(path) as image:
        return image.convert('L').point(lambda value: 255 if value else 0)


def _write_once(image, path):
    if not path.is_file():
        image.save(path)
    return path


def _reveal(tools, original, removed, targets, directory, stop, seed):
    """Segment in the coherent FLUX view and keep layout evidence anchored to the original."""
    directory.mkdir(parents=True, exist_ok=True)
    with Image.open(original) as source:
        source = source.convert('RGB')
    region = Image.new('L', source.size)
    for row in removed:
        region = ImageChops.lighter(region, _visible_mask(row['mask_path']))
    # In a mutual occlusion the shared region can touch the target's own visible pixels.
    for row in targets:
        region = ImageChops.subtract(region, _visible_mask(row['mask_path']))
    if not region.getbbox():
        return {}
    _write_once(region, directory / 'edit_mask.png')
    labels = ', '.join(row['label'] for row in targets)
    prompt = ('Remove the foreground objects ' + ', '.join(row['label'] for row in removed) +
              '. Complete the hidden portions of ' + labels + ' in place. Preserve the original camera, '
              'scale, silhouettes of visible portions and lighting. Do not add or relocate objects.')
    generated = directory / 'flux.png'
    if not generated.is_file():
        tools.execute('diffusion', {**generation_defaults('diffusion'), 'width': source.width,
                      'height': source.height, 'seed': seed, 'prompt': prompt, 'image': str(original),
                      'output': str(generated)}, directory / 'flux', stop)
    with Image.open(generated) as edited:
        if edited.size != source.size:
            raise ValueError('FLUX edit changed the reference canvas size')
    # Pasting just the edited region back leaves a color seam shaped like the
    # removed foreground object. SAM3 can turn that seam into a hole in a solid asset.
    completed = directory / 'completed_instances'
    completed.mkdir(exist_ok=True)
    spec = {'image': str(generated), 'output_dir': str(completed / 'segmentation'),
            'confidence': generation_defaults('sam3').get('threshold', .2),
            'instances': image_instances([{**row, 'box': row['reference_box']} for row in targets], source.size)}
    segments = tools.execute('sam3', spec, completed / 'sam3', stop).get('segments', [])
    by_id = {segment.get('instance_id'): segment for segment in segments}
    recovered = {}
    for target in targets:
        identity = target['object_id']
        if identity not in by_id:
            continue
        candidate = _visible_mask(Path(spec['output_dir']) / by_id[identity]['mask'])
        original_mask = _visible_mask(target['mask_path'])
        added = ImageChops.multiply(candidate, region)
        overlap = ImageChops.multiply(candidate, original_mask).histogram()[255]
        if overlap < original_mask.histogram()[255] * .5 or not added.getbbox():
            continue
        # Only newly revealed pixels inside the original occlusion can affect extent.
        # The asset uses the full, self-consistent edited image and its own SAM3 mask.
        extent = ImageChops.lighter(original_mask, added)
        target['reference_extent_mask'] = str(_write_once(extent, completed / (identity + '.png')))
        recovered[identity] = (generated, Path(spec['output_dir']) / by_id[identity]['mask'])
    return recovered


def _upstream(key, rows):
    pending = list(rows[key].get('occluded_by', []))
    seen = set()
    while pending:
        current = pending.pop()
        if current not in seen and current in rows:
            seen.add(current)
            pending.extend(rows[current].get('occluded_by', []))
    return seen


def _complete_at_border(tools, source, mask_path, row, directory, stop, seed, *, missing_parts=None):
    """Complete a frame-truncated asset on a separate canvas while keeping its original evidence."""
    original_mask = _visible_mask(mask_path)
    width, height = original_mask.size
    x0, y0, x1, y1 = original_mask.getbbox()
    if not missing_parts and not (x0 == 0 or y0 == 0 or x1 == width or y1 == height):
        return None
    directory.mkdir(parents=True, exist_ok=True)
    observed = crop_instance(source, mask_path, directory / 'observed')[0]
    with Image.open(observed) as crop:
        rgb = crop.convert('RGB')
    cutout_mask = _visible_mask(directory / 'observed/mask.png')
    if missing_parts:
        width = height = 1024
    canvas = Image.new('RGB', (width, height), 'white')
    factor = min(.55 * width / rgb.width, .55 * height / rgb.height)
    size = (max(1,round(rgb.width * factor)), max(1,round(rgb.height * factor)))
    offset = ((width-size[0])//2, (height-size[1])//2)
    canvas.paste(rgb.resize(size, Image.Resampling.LANCZOS), offset)
    visible = Image.new('L', canvas.size)
    visible.paste(cutout_mask.resize(size, Image.Resampling.NEAREST), offset)
    input_path = _write_once(canvas, directory / 'canvas.png')
    generated = directory / 'flux.png'
    prompt = ('Complete the single cropped ' + row['label'] + ' in this product photograph. Extend the '
              'missing portions beyond its cut edges within the white margins. Keep the shown parts, '
              'material, proportions and viewing angle. Show one entire object isolated on white.')
    if missing_parts:
        prompt += ' Restore the visibly missing structure: ' + missing_parts
    tools.execute('diffusion', {**generation_defaults('diffusion'), 'width':width, 'height':height,
                  'seed':seed, 'prompt':prompt, 'image':str(input_path), 'output':str(generated)},
                  directory/'flux', stop)
    with Image.open(generated) as edit:
        if edit.size != canvas.size:
            raise ValueError('FLUX object completion changed its canvas size')
        # The completed object can occupy a different footprint on this isolated canvas.
        # Pasting the observed crop here would create duplicated parts and texture seams.
        result = generated
    seg_dir = directory/'segmentation'
    segments = tools.execute('sam3', {'image':str(result), 'output_dir':str(seg_dir),
                             'confidence':generation_defaults('sam3').get('threshold', .2),
                             'prompts':[row['segmentation_prompt']]}, directory/'sam3', stop).get('segments', [])
    best = None
    overlap = 0
    for seg in segments:
        mask = _visible_mask(seg_dir/seg['mask'])
        common = ImageChops.multiply(mask, visible).histogram()[255]
        if common > overlap and ImageChops.subtract(mask, visible).getbbox():
            best, overlap = mask, common
    if best is None or overlap < .5 * visible.histogram()[255]:
        return None
    return result, _write_once(best, directory/'completed_mask.png')


def instance_sources(tools, image, proposals, work, stop, seed, reconstruct):
    """Peel front-to-back. Isolate each member of an occlusion cycle without recursive guessing."""
    rows = {row['object_id']: row for row in proposals}
    remaining = {key: row for key, row in rows.items() if row['representation'] == 'trellis'}
    extracted = set()
    sources = {}
    history = []
    ancestors = {key: _upstream(key, rows) for key in rows}
    for level in range(1, MAX_LAYERS + 1):
        if not remaining:
            break
        # A visible front object or a whole mutually occluding group can be processed
        # once all its external foreground dependencies have left the current layer.
        ready = [r for key, r in remaining.items() if all(key in ancestors[k]
                 for k in ancestors[key].intersection(remaining) if k != key)]
        cyclic = {r['object_id'] for r in ready if r['object_id'] in ancestors[r['object_id']]}
        recovered = {}
        pending = []
        for row in ready:
            blockers = row.get('occluded_by', [])
            if not blockers:
                recovered[row['object_id']] = (image, Path(row['mask_path']))
            elif all(k in rows for k in blockers):
                expected = extracted | cyclic
                if all(k in expected or rows[k]['representation'] != 'trellis' for k in blockers):
                    pending.append(row)
        ordinary = [r for r in pending if r['object_id'] not in cyclic]
        groups = ([ordinary] if ordinary else []) + [[r] for r in pending if r['object_id'] in cyclic]
        for group in groups:
            target_ids = {r['object_id'] for r in group}
            blocker_ids = sorted(set().union(*(ancestors[k] for k in target_ids)) - target_ids)
            destination = work / 'layers' / str(level)
            if group[0]['object_id'] in cyclic:
                destination /= group[0]['object_id']
            recovered.update(_reveal(tools, image, [rows[k] for k in blocker_ids], group,
                                     destination, stop, seed))
        batch = []
        for row in ready:
            key = row['object_id']
            remaining.pop(key)
            if key in recovered:
                sources[key] = (*recovered[key], level)
                source, mask = recovered[key]
                asset_dir = work / 'assets' / key
                border_dir = work / 'layers' / str(level) / ('outpaint_' + key)
                extent = row.pop('reference_extent_mask', None)
                if extent:
                    asset_dir /= 'completed_view'
                    border_dir = asset_dir / 'border'
                # Extrapolated pixels are only used for appearance; camera geometry stays on the original image.
                completed = (None if level == MAX_LAYERS else _complete_at_border(
                    tools, source, mask, row, border_dir, stop, seed))
                crop_dir = asset_dir / ('crop_outpaint' if completed else 'crop')
                crop = crop_instance(*(completed or (source, mask)), crop_dir)
                row['asset_source'] = {'layer': level, 'image': str(recovered[key][0]),
                                       'mask': str(recovered[key][1]), 'crop': str(crop[0]),
                                       **({'reference_extent_mask': extent} if extent else {}),
                                       'diffusion_completed': recovered[key][0] != image,
                                       'border_completion': str(completed[0]) if completed else None}
                batch.append((row, *crop))
                extracted.add(key)
        if batch:
            reconstruct(batch)
        history.append({'layer': level, 'instances': [r['object_id'] for r in ready],
                        'usable': list(recovered), 'mutual_occlusion': bool(cyclic)})
        record_progress(work, 'reference_layout', phase='occlusion_layer', layer=level, usable=len(recovered))
    write_json(work / 'layers.json', history)
    return sources, history


def crop_instance(source, mask_path, directory):
    """Use the same padded bounds for the isolated RGB and silhouette passed to TRELLIS."""
    directory.mkdir(parents=True, exist_ok=True)
    mask = _visible_mask(mask_path)
    box = mask.getbbox()
    if box is None:
        raise ValueError('Cannot reconstruct an empty instance mask')
    x0, y0, x1, y1 = box
    pad = max(2, round(max(x1 - x0, y1 - y0) * .06))
    bounds = (max(0, x0-pad), max(0, y0-pad), min(mask.width, x1+pad), min(mask.height, y1+pad))
    with Image.open(source) as original:
        foreground = Image.composite(original.convert('RGB'), Image.new('RGB', mask.size, 'white'), mask)
    return (_write_once(foreground.crop(bounds), directory / 'object.png'),
            _write_once(mask.crop(bounds), directory / 'mask.png'))
