"""Explicit native spatial context; rendered-view acceptance remains independent."""
from capabilities.scene_authoring.contracts.scene_design import validate_reference
from capabilities.scene_authoring.contracts.scene_design import _review_reference_vector as _vector
from capabilities.scene_authoring.contracts.scene_design import _review_reference_dot as _dot
from capabilities.scene_authoring.contracts.scene_design import _review_reference_unit as _unit

FACING_GUIDANCE = (
    '\nFor unidirectional relations with type=facing in visual_relations only, add to the corresponding relation_checks entries '
    'front_cue (the functional front or inferable front structure of the source object visible from this view) and '
    'front_to_target (choose exactly one of toward, away, unclear). Combined with existing camera positions: for example, from backrest to seat front edge is the sitter’s facing direction,'
    'Explain the target’s location relative to this orientation; if needed, reference another real-camera position in the observation.'
    'Center lines, yaw, object names, or intended use alone are insufficient evidence. Use ’away’ for back-facing, and ’unclear’ for indistinguishable or conflicting evidence.'
    'Both have passed=false; task-relevant orientation requires positive evidence. Check only source-to-target as required by the brief; do not independently require target back-view or strict coaxiality.'
)


# Check visible cues of source objects for explicit orientation relationships, ignoring camera metadata without per-object segmentation records.
def facing_observation_issue(relation, row, capture_frames):
    pair = f"{relation['source']} -> {relation['target']}"
    direction = row.get('front_to_target')
    if direction == 'away':
        return f'{pair}: the observed functional front faces away from the target'
    cue = row.get('front_cue')
    if direction != 'toward' or not isinstance(cue, str) or not cue.strip():
        return f'{pair}: facing needs a visible functional-front cue and its direction toward the target'
    for frame in capture_frames:
        if (not isinstance(frame, dict) or not isinstance(frame.get('frame_id'), str) or
                row.get('view') != frame['frame_id'] + '.png'):
            continue
        objects = frame.get('objects')
        if isinstance(objects, list) and not any(
                isinstance(obj, dict) and obj.get('object_id') == relation['source'] for obj in objects):
            return f'{pair}: the captured view cited for the functional front does not show the source object'
        return None
    return f'{pair}: cite a captured scene camera view for the functional front'


GUIDANCE = '''Spatial review first fixes the reference, then examines all actual images: world direction, camera image direction, user orientation, and desk front edge are distinct definitions. The desk ’front/front area’ typically refers to the side near the user; ’in front of the user’ refers to their facing direction and must be distinguished according to the saved front definition. Do not treat the top of the image as North/back or the bottom as front, nor rewrite the same relation after changing the camera position. The local coordinate projections below come from this native final center, proving only direction and positional relations; they cannot alone prove object identity, operability, contact, or livability compliance, which must still be verified per image. If direction definitions are missing or coordinates conflict with visual interpretation, first clarify which reference and which actual image are cited, suggesting clarification summaries or improved observation; do not directly provide displacement fixes based on low-confidence visual impressions.
Support is judged across the entire capture set: occlusion in one image does not mean confirmation is impossible across all images. The main image or any single image need not simultaneously present all scene requirements unless the original requirement explicitly specifies that this camera position must include the object. Windows and light sources are verified in their corresponding actual camera positions; if the camera faces the opposite side and the window is out of frame, this cannot be used to assert window absence or require moving the window. Lighting effects are still judged by illumination in the actual images, and light source identity must be supported by the corresponding view. Check other attached camera positions for the same object; if the native support receipt passes and another actual image clearly shows the base resting on the tabletop, invisibility in a single view is treated only as an observation limitation and must not simultaneously report missing support. Failure is still required if necessary contact cannot be confirmed in any camera position, or if actual images clearly show floating/interpenetration. Conflicts between real images and native receipts must be preserved and investigated. Do not claim image compliance based solely on declared support or stable=true. issues, life_review, and brief_alignment must be consistent regarding the same fact, providing specific image names and observations; contact confirmed in one image cannot be globally claimed as completely unverified.
Repair suggestions must first specify the concrete defect, all actual images supporting it, references, and native facts. If confidence is low or evidence conflicts, suggest clarifying references/adding observations rather than moving supported objects; defects that are clearly visible but genuinely non-livable are retained as usual. If positional adjustment is truly necessary, specify the expected improvement and the support margins, collisions, circulation, operational space, and original hard requirements to be protected; native pre-validation is still required before execution, followed by re-capture acceptance. Do not reverse-engineer floating, overhang, interpenetration, or posture errors to accommodate a single visual opinion.'''


# Resolve the declared coordinate system from the final native center to generate review spatial context without falling back to authoring pose.
def review_spatial_context(brief, evidence, native_checks=()):
    """Resolve declared frames from final native centers; no authored-pose fallback."""
    context = {'schema': 'benchforge.review-spatial-context/v1',
               'authority': 'native coordinate/support context only; actual images still determine visual/life acceptance',
               'resolved_frames': [], 'directional_facts': [], 'unresolved_reference': [],
               'native_support_checks': [{k: row[k] for k in ('index','type','source','target','passed','advisory','evidence','basis') if k in row}
                                        for row in native_checks if isinstance(row, dict)]}
    entities = evidence.get('entities', {})
    try:
        reference = validate_reference(brief, set(entities))
    except ValueError as error:
        context['unresolved_reference'].append(str(error))
        return context
    context['reference_declaration'] = reference
    if not isinstance(reference, dict):
        context['reference_scope'] = 'text-only reference; do not infer numerical axes from camera framing'
        return context
    up = _unit(_vector(reference['world_up'], 'world_up'), 'world_up')
    # Read the final capture center with metric unit basis, explicitly reporting unavailability if missing.
    def center(oid):
        entity = entities.get(oid, {})
        for key in ('current_center', 'final_center', 'settled_center'):
            if entity.get(key) is not None:
                # Native entity world transforms are recorded in world meters.
                if 'meter' not in str(entity.get('world_transform_convention', '')):
                    raise ValueError(oid + ': native center units are not recorded as world meters')
                return _vector(entity[key], oid + '.' + key)
        raise ValueError(oid + ': final captured center unavailable')
    resolved = {}
    for frame in reference['frames']:
        try:
            origin = center(frame['origin_object_id'])
            if frame['kind'] == 'user':
                observer, target = center(frame['observer_object_id']), center(frame['facing_target_object_id'])
                look = tuple(b-a for a,b in zip(observer,target))
                forward = _unit(tuple(v-_dot(look,up)*u for v,u in zip(look,up)), 'captured user forward')
                right = _unit((forward[1]*up[2]-forward[2]*up[1], forward[2]*up[0]-forward[0]*up[2],
                               forward[0]*up[1]-forward[1]*up[0]), 'captured observer right')
                front = forward if frame['front'] == 'observer_forward' else tuple(-v for v in forward)
            else:
                front = _unit(_vector(frame['front_world'], 'front_world'), 'front_world')
                right = _unit(_vector(frame['right_world'], 'right_world'), 'right_world')
            row = {'id':frame['id'], 'kind':frame['kind'], 'origin_object_id':frame['origin_object_id'],
                   'origin_m':list(origin),'front_world':list(front),'right_world':list(right),'up_world':list(up),
                   'front_definition':frame.get('front','explicit_world_axis'),
                   'basis':'declared semantics and final captured centers; actual facing still needs image verification'}
            resolved[frame['id']] = row
            context['resolved_frames'].append(row)
        except ValueError as error:
            context['unresolved_reference'].append(str(error))
    for index, relation in enumerate(brief.get('relations', [])):
        frame = resolved.get(relation.get('reference_frame'))
        if frame is None:
            continue
        try:
            source = center(relation['source'])
            delta = tuple(a-b for a,b in zip(source,frame['origin_m']))
            projections = {key:_dot(delta,frame[key+'_world']) for key in ('right','front','up')}
            directions = relation.get('expected_direction', [])
            signed = {'right':projections['right'], 'left':-projections['right'],
                      'front':projections['front'], 'back':-projections['front'],
                      'above':projections['up'], 'below':-projections['up']}
            context['directional_facts'].append({'index':index,'source':relation['source'],'target':relation['target'],
                'reference_frame':frame['id'],'world_delta_m':list(delta),'projections_m':projections,
                'expected_direction':directions,'declared_direction_signs':{name:signed[name] for name in directions},
                'basis':'captured center projection; no visible-contact or life pass assertion'})
        except ValueError as error:
            context['unresolved_reference'].append(str(error))
    return context
