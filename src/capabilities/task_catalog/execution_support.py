"""Static execution coverage; catalog reads never import dataset generators."""

from capabilities.task_catalog.interactive_programs import (
    INTERACTIVE_PROGRAM_IDS, NATIVE_EPISODES, SYMBOLIC_EPISODES, LONG_HORIZON_STRUCTURED_SCHEMA,
)

BUILTINS = {
    f"{task}-T{i:02}" for task in ("C01", "C04", "C44", "P001", "P002") for i in range(1, 4)
} | {"C43-T01", "C43-T03"}


NATIVE_CENTER_COUNT = "native-center-count/v1"
DEPTH_LABELS = ("Smaller", "Larger", "Same")
MOUNT_CONTRACT = 'benchforge.embodied-sensor-mount/v1'
CAMERA_SELECTORS = {
    "id": "/frame_id",
    "convention": "/camera/convention",
    "matrix_layout": "/camera/matrix_layout",
    "depth_kind": "/depth_kind",
    "transform": "/camera/T_world_camera_usd",
}


PUBLIC_PROGRAM_IDS = frozenset({
    'C10-T01', 'C18-T01', 'C26-T01', 'C35-T01', 'C37-T01', 'C38-T01', 'C39-T01',
    'C40-T01', 'C41-T01', 'C45-T01', 'C52-T01', 'C53-T01',
    'C54-T01', 'C58-T01', 'C59-T01', 'C61-T01', 'C64-T01', 'C71-T01', 'C72-T01',
    'C74-T01', 'P004-T01', 'C34-T02', 'C36-T01', 'C42-T01', 'C46-T02',
    'C49-T03', 'C50-T03', 'C75-T03', 'C31-T02', 'C51-T01',
})
NATIVE_PROGRAM_INPUTS = {
    'C62-T01': 'Accepted cuboid and geometric grasp interface with pad size, axis clearances and candidate approach poses.',
    'C19-T03': 'Accepted object ID, visible public view, and a semantic front axis authored in accepted USD.',
    'C23-T01': 'Two public views of the same axis-aligned box building, with native world normals and instance IDs.',
    'C29-T01': 'Public depth views and grid_spec with XY origin, cell size, floor height and included object kinds.',
    'C30-T01': 'Public view of the accepted pull handle; USD handle relationship and tool jaw opening.',
    'C67-T01': 'Accepted world AABBs and world coordinates for the declared geometry classes.',
    'P003-T01': 'Two visible accepted entity IDs and the world XYZ frame.',
    'C08-T01': 'Accepted rectangular room bounds; parameters.room is the room ID.',
    'C12-T01': 'One target of the accepted geometry kind; candidate ID to AABB [min,max], metres; IoU >= 0.5.',
    'C13-T01': 'Exact unique accepted object label and candidate ID to AABB [min,max], metres.',
    'C14-T01': 'First public image; exact unique object label; candidate ID to [column,row].',
    'C22-T01': 'Building entity ID; first image is the north reference, second image is the query. Use north, south, east or west.',
    'C27-T01': 'Two calibrated images with optical depth; first point [column,row], second candidate IDs to pixels.',
    'C28-T03': 'Two public captures in A/B order and an accepted entity ID. Use A, B, both or neither.',
    'C32-T01': 'Fixed world XYZ dominant signed axis; candidate IDs map to described relations.',
    'C55-T01': 'First calibrated public view, entity IDs A/B and signed yaw in degrees (positive turns right).',
    'C63-T03': 'Target entity ID and a map from viewpoint ID to public image index.',
    'C65-T03': 'Single accepted primitive and mutually exclusive classes from sphere, cylinder, cone, cube and cuboid.',
    'C66-T01': 'Accepted world AABBs and the declared class set of geometry kinds.',
    'C68-T01': 'First calibrated image and polygon vertices [column,row]; boundary counts.',
    'C69-T01': 'Two accepted axis-aligned closed box primitives; only positive volume counts.',
    'C02-T01': 'First public image; parameters.pixel={row,column}, zero based.',
    'C17-T01': 'First public image at zero pitch; convention=right-hand rule about the camera back axis.',
    'C20-T01': 'parameters.A/B are zero-based public image indices; axes=right, up, back. Use left, right, up, down, in front or behind.',
    'C21-T01': 'parameters.A/B are zero-based public image indices.',
    'C24-T01': 'Accepted entity IDs A/B; frame=world XYZ.',
    'C25-T01': 'Accepted entity IDs A/B/C, world +Z up. Use left, right, in front or behind.',
    'C60-T01': 'Accepted entity IDs A/B, expressed in world XYZ metres.',
}


TRAJECTORY_PROGRAM_INPUTS = {
    'C15-T01': 'Registered native public frames with fixed camera orientation. Use left, right, up, down, forward or backward.',
    'C16-T01': 'Registered native fixed-camera frames; exact native object prim path; world XYZ. Use stationary or a signed world axis.',
    'C33-T01': 'Registered native body motion and candidate descriptions under world XYZ.',
    'C48-T01': 'Public labels to displayed frame indices and a declared monotonic world-axis cue.',
    'C56-T01': 'Registered robot end-effector samples and a frozen world-axis step/action interface.',
    'C57-T01': 'Registered fixed-orientation samples and a frozen world-axis step/action interface.',
    'C73-T01': 'Registered public samples; exact native physics tick and native object prim paths.',
    'C76-T01': 'Registered public frame candidates; target native prim, world position and radius.',
}


PHYSX_ENVIRONMENT = 'BenchForge isolated CPU PhysX manipulation scene v1'
GRIPPER_ACTIONS = {
    'close': {'action': 'close'},
    'open': {'action': 'open'},
    'move': {'action': 'move', 'offset_m': 'world XYZ metres; length at most 0.24'},
    'wait': {'action': 'wait'},
}
JOINT_ACTION = {'joint': {'action': 'joint', 'position_m': 'target travel in 0–0.32 metres'}}


def native_interaction_parameters(template_id):
    """Public inputs for the scene actually instantiated by this program."""
    common = {'environment': PHYSX_ENVIRONMENT}
    if template_id == 'C81-T01':
        return {**common, 'object': 'orange rigid cube',
                'destination': 'green ground region centred at world XY (0.45, 0) metres',
                'action_spec': GRIPPER_ACTIONS}
    if template_id == 'C82-T01':
        return {**common, 'drawer': 'blue single-axis drawer',
                'action_spec': {**JOINT_ACTION, 'wait': GRIPPER_ACTIONS['wait']}}
    if template_id == 'C83-T01':
        return {**common, 'object': 'orange rigid cube',
                'appliance': 'enclosure centred at world XY (0.45, 0) metres with a blue sliding lid',
                'action_spec': GRIPPER_ACTIONS | JOINT_ACTION}
    raise ValueError('Unknown native manipulation template')


def fixed_program(template_id):
    """Return the immutable executable binding of this template revision."""
    entry = supports(template_id).get('native_derivation')
    return entry['oracle'] if entry else None


def execution_template_id(template):
    """V3 parents describe lineage. Legacy variants inherit their parent's execution rules."""
    if 'composition_anchor' in template:
        return template['id']
    return template.get('base_template_id', template['id'])


def template_program_binding(template):
    """Resolve the answer program from a compiled V3 contract or the registered catalog."""
    if 'composition_anchor' in template and 'operator_program' in template:
        from capabilities.task_catalog.composed_templates import program_binding

        return program_binding(template['id'])
    return fixed_program(template['id'])


def camera_inputs(view_path):
    return {name: {"path": str(view_path), "selector": pointer}
            for name, pointer in CAMERA_SELECTORS.items()}


def center_inputs(evidence_path, entity_ids):
    def field(entity, name):
        escaped = entity.replace("~", "~0").replace("/", "~1")
        return {"path": str(evidence_path), "selector": f"/entities/{escaped}/{name}"}
    return [{"id": field(entity, "id"), "center": field(entity, "current_center")}
            for entity in entity_ids]


def _retained_support(adapter, requirements=None):
    from capabilities.task_catalog.observation_contracts import MULTI_ROOM_CONTROLLER_VERSION

    required = requirements or {}
    live = required.get('retained_sensor_channels', [])
    horizon = required.get('long_horizon_controller')
    if adapter == 'C82-T01':
        return {
            'schema': 'benchforge.retained-interaction/v1', 'controller_version': 'ovphysx-single-dof/v1',
            'required_scene': ['fixed_base_articulation', 'one_driven_prismatic_or_revolute_joint',
                               'enabled_link_colliders', 'perspective_camera'],
            'required_controls': ['success', 'budget_failure'],
        }
    versions = {
        'C81-T01': ['ovphysx-contact-gripper/v1', MULTI_ROOM_CONTROLLER_VERSION],
        'C83-T01': ['ovphysx-contact-gripper-joint/v1'],
    }.get(adapter)
    if not versions:
        return None
    selected = horizon or (MULTI_ROOM_CONTROLLER_VERSION if live else None)
    return {
        'schema': 'benchforge.retained-interaction/v2',
        'controller_versions': [selected] if selected else versions,
        'long_horizon_controller_versions': [selected] if selected else versions,
        'required_controls': ['success', 'budget_failure'],
        'answer_step': 'Use the executed action index from the successful control.',
        **({'required': True} if selected else {}),
        **({'sensor_channels': live} if live else {}),
        **({'long_horizon_required': True} if horizon else {}),
    }


# Report whether templates include built-in procedural generators and evidence binding capabilities, clarifying verification scope.
def supports(template_id, *, observation_requirements=None):
    _, composed, revision = template_id.partition('-X-')
    if composed:
        from capabilities.task_catalog.catalog_source import builtin_templates
        from capabilities.task_catalog.composed_templates import program_binding
        from capabilities.task_catalog.template_admission import approved_templates, planned_templates
        import re

        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}', revision):
            return {}
        bases = builtin_templates()
        rows = approved_templates(bases, template_id)
        row = rows[0] if rows else planned_templates().get(template_id)
        if row is None:
            return {}
        adapter = row.get('controller_id')
        requirements = row.get('observation_requirements') if observation_requirements is None else observation_requirements
        retained = _retained_support(adapter, requirements)
        if retained and retained.get('long_horizon_controller_versions'):
            retained['long_horizon_schema'] = LONG_HORIZON_STRUCTURED_SCHEMA
        shortcuts = {}
        if row['protocol']['interaction_required'] and row.get('reasoning_contract'):
            if not (retained or {}).get('required'):
                shortcuts['shortcut_actions'] = (
                    'Map each omission control ID to a completed base-task action sequence satisfying only the reduced goal.'
                )
            if retained:
                shortcuts['shortcut_executions'] = (
                    'Map each omission control ID to an item-bound retained execution receipt satisfying only the reduced goal.'
                )
        return {
            'program_generator': False, 'evidence_binding': True,
            'native_derivation': {
                    'schema': 'benchforge.native-derivation/v1', 'oracle': program_binding(template_id),
                    'program': row['operator_program'],
                    'inputs': row['candidate_design']['evidence_requirements'],
                    **({'evidence_roles': row['evidence_roles']} if 'evidence_roles' in row else {}),
                    **shortcuts,
            },
            **({'controller_id': adapter} if adapter else {}),
            **({'retained_interaction': retained} if retained else {}),
        }
    base_id, separator, _ = template_id.partition('-V-')
    if separator:
        return {**supports(base_id, observation_requirements=observation_requirements),
                'program_generator': False, 'reviewed_variant_of': base_id}
    if template_id in NATIVE_EPISODES or template_id == 'C47-T01':
        retained = _retained_support(template_id, observation_requirements)
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'native CPU PhysX execution',
            'native_derivation': {
                'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                'inputs': NATIVE_EPISODES.get(template_id, 'Rigid-body release, horizon and candidate outcomes.'),
            },
            **({'fixed_parameters': native_interaction_parameters(template_id)}
               if template_id in NATIVE_EPISODES else {}),
            **({'retained_interaction': retained} if retained else {}),
        }
    if template_id in SYMBOLIC_EPISODES:
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'executed symbolic episode',
            'native_derivation': {
                'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                'inputs': SYMBOLIC_EPISODES[template_id],
            },
        }
    if template_id in TRAJECTORY_PROGRAM_INPUTS:
        return {
            'program_generator': False, 'evidence_binding': True, 'scope': 'registered native trajectory replay',
            'native_derivation': {'schema': 'benchforge.native-derivation/v1', 'oracle': template_id.lower() + '/v1',
                                  'inputs': TRAJECTORY_PROGRAM_INPUTS[template_id]},
        }
    if template_id in PUBLIC_PROGRAM_IDS | NATIVE_PROGRAM_INPUTS.keys():
        public = template_id in PUBLIC_PROGRAM_IDS
        return {
            "program_generator": template_id in BUILTINS,
            "evidence_binding": True,
            "scope": "fixed replay from public parameters" if public else "fixed replay from accepted capture",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": template_id.lower() + "/v1",
                "inputs": NATIVE_PROGRAM_INPUTS.get(template_id, "Exact question parameter bindings"),
            },
        }
    view_and_extent = {
        "C03-T01": ("native-camera-distance/v1", {"frame_id": "first public native view",
                    "entity_id": "accepted entity matching parameters.object"}, "3D camera-center distance in metres"),
        "C06-T01": ("native-pixel-depth-groups/v1", {"frame_id": "first public native view"},
                    "supply parameters.points and reference as public {id,row,column}; split by reference depth and sort each group"),
        "C07-T02": ("native-longest-span/v1", {"entity_id": "accepted entity matching parameters.object"},
                    "longest local geometric span in centimetres"),
    }
    if template_id in view_and_extent:
        oracle, fields, scope = view_and_extent[template_id]
        return {"program_generator": False, "evidence_binding": True, "scope": scope,
                "validation": "replay from accepted native capture evidence",
                "native_derivation": {"schema": "benchforge.native-derivation/v1", "oracle": oracle, "inputs": fields, **fields}}
    if template_id == "C05-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "optical-axis depth ordering for two objects in an accepted camera frame",
            "validation": "replay using the certified camera transform and accepted object centers",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-camera-depth-order/v1",
                "inputs": {"camera": camera_inputs("<accepted capture/<camera>.json>"),
                           "objects": center_inputs("<accepted capture/evidence.json>", ["<A>", "<B>"])},
                "answer_labels": list(DEPTH_LABELS),
                "record.parameters": {"camera": "public frame ID", "A": "accepted entity ID",
                               "B": "distinct accepted entity ID", "epsilon": "depth tolerance in metres"},
            },
        }
    if template_id == "C07-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "dominant axis of an accepted mesh",
            "validation": "replay from the accepted flattened USD and entity evidence",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-mesh-axis/v1",
                "inputs": {"entity_id": "accepted entity matching the public object"},
                "entity_id": "accepted entity matching the public object",
            },
        }
    if template_id == "C09-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "compare the longest local geometric extent of two accepted meshes",
            "validation": "replay from accepted flattened geometry or axis-aligned inspected bounds",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": "native-mesh-size-order/v1",
                "inputs": "Use accepted geometry for record.parameters.A and B; no separate selectors are required.",
                "record.parameters": {"A": "accepted entity ID", "B": "distinct accepted entity ID",
                               "dimension": "longest_local_span", "epsilon": "size tolerance in metres"},
            },
        }
    if template_id == "C11-T01":
        return {
            "program_generator": False,
            "evidence_binding": True,
            "scope": "count distinct accepted 3D centers within the stated radius, excluding the anchor",
            "validation": "service replay from accepted native JSON selectors",
            "native_derivation": {
                "schema": "benchforge.native-derivation/v1",
                "oracle": NATIVE_CENTER_COUNT,
                "inputs": {"objects": center_inputs("<accepted capture/evidence.json>", ["<anchor>", "<candidate>"])},
                "object_scope": "Include the anchor exactly once and every candidate in the publicly declared counting set. Replay excludes the anchor from the count.",
                "record.parameters": {"anchor": "matching native entity ID", "radius": "positive radius in metres"},
            },
        }
    result = {
        "program_generator": template_id in BUILTINS,
        "evidence_binding": True,
        "scope": "calibrated synthetic geometry / explicit rules"
        if template_id in BUILTINS
        else "requires task-specific source evidence and oracle; no generic substitute",
        "validation": "adapter tests and generated artifacts; not real-world validity or training transfer",
    }
    if template_id in BUILTINS:
        result["native_derivation"] = {
            "schema": "benchforge.native-derivation/v1",
            "oracle": "builtin-template/v1",
            "inputs": "Bind each oracle input to an accepted JSON field or certified retained-frame selector.",
        }
        if template_id in {"C01-T01", "C01-T03", "C04-T01", "C04-T02"}:
            leaf = {"path": "<accepted capture/evidence.json>", "selector": "/entities/<entity_id>/current_center"}
            obj = {"center": leaf}
            if template_id.startswith("C04"):
                obj = {**obj, "id": {**leaf, "selector": "/entities/<entity_id>/id"}}
            recipe = {"objects": [obj, obj]}
            if template_id == "C01-T03":
                recipe["requested_unit"] = {"path": "<accepted JSON>", "selector": "<unit field>"}
            result["native_derivation"]["inputs"] = recipe
            result["native_derivation"]["calculation"] = (
                "math.dist(objects[0]['center'], objects[1]['center']); preserve the full float. "
                "Return {'value': distance, 'unit': 'm'} for C01-T01. C01-T03 returns the exact native requested_unit; multiply by 100 only for cm."
                if template_id.startswith("C01") else
                "Sort candidates by (math.dist(anchor.center, candidate.center), candidate.id). "
                "C04-T01 returns {'choice_id': first_id}; C04-T02 returns {'sequence': ordered_ids}.")
            result["native_derivation"]["object_order"] = (
                "Anchor first, then all candidate objects in the displayed order." if template_id.startswith("C04")
                else "Two measured points in order. Replace each placeholder with the corresponding certified field.")
    return result


def event_requirement(template, requirements=None):
    from capabilities.scene_library.trajectory_events import validate_event

    requirements = template.get('observation_requirements') if requirements is None else requirements
    if requirements is None:
        return None
    if not isinstance(requirements, dict):
        raise ValueError('Template observation requirements must be an object')
    if 'event' not in requirements:
        return None
    event = validate_event(requirements['event'], subject_key='subject_role')
    parameters = {parameter['name'] for parameter in template['parameters']}
    for key in ('subject_role', 'other_role'):
        if key not in event:
            continue
        role = event[key]
        if role.split('.', 1)[0] not in parameters or any(not part for part in role.split('.')):
            raise ValueError(f'Native event {key} must name a declared template parameter or its object field')
    return event


def episode_requirements(template, annotations):
    """Keep capture requirements per template, with a separate batch policy."""
    base = (template.get('controller_id') if 'composition_anchor' in template
            else template.get('base_template_id', template['id']))
    robot = bool(annotations.get('require_robot_locomotion'))
    event = event_requirement(template)
    requirements = template.get('observation_requirements') or {}
    physical_interaction = requirements.get('require_physical_interaction', False)
    embodied_sensor = requirements.get('sensor_mount_contract') == MOUNT_CONTRACT
    if type(physical_interaction) is not bool:
        raise ValueError('require_physical_interaction must be a boolean')
    channels = requirements.get('channels', ())
    from capabilities.task_catalog.observation_contracts import sensor_channels

    sensors = sensor_channels(channels)
    kinds = {role['kind'] for role in template.get('evidence_roles', {}).values()}
    return {
        **({'sensor_channels': sorted(sensors)} if sensors else {}),
        'motion_source': ('body' if base in {'C16-T01', 'C33-T01', 'C47-T01', 'C73-T01'}
                          or robot or event or physical_interaction else 'camera'),
        **({'event': event} if event else {}),
        **({'require_physical_interaction': True} if physical_interaction else {}),
        'registered_trajectory': bool(robot or event or physical_interaction or embodied_sensor
                                      or annotations.get('require_native_episode')
                                      or sensors or 'trajectory' in kinds or base in TRAJECTORY_PROGRAM_INPUTS
                                      or (base == 'C75-T03' and requirements.get('native_object_lifecycle') is True)),
        'interactive_episode': template['protocol']['interaction_required'],
        'history_access': template['protocol'].get('history_access_required', False),
        'robot_locomotion': robot,
    }
