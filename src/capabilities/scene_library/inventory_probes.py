"""Probe accepted files once at creation or explicit backfill, outside the catalog read path."""
from capabilities.dataset_authoring.fixed_geometry import semantic_inventory
from capabilities.dataset_authoring.fixed_native import has_native_geometry
from capabilities.scene_library.body_preview import motion_inventory
from capabilities.scene_library.inventory import scene_inventory


def capture_inventory(directory, program, evidence, receipt):
    revision = directory.name.removeprefix('revision_')
    if not revision.isdecimal():
        return scene_inventory(program, evidence, receipt)
    scene = {'source_directory': str(directory), 'task_id': directory.parent.name,
             'revision': int(revision),
             'artifacts': [str(directory / name) for name in receipt.get('evidence_versions', {})]}
    probes = {}
    if has_native_geometry(scene):
        for field in ('front_axis', 'pull_handle'):
            targets = semantic_inventory(scene, field)
            if targets is not None:
                probes[field] = 'available' if targets else 'no_valid_target'
    if {'program.json', 'capture/evidence.json'} <= set(receipt.get('evidence_versions', {})):
        for name, references in (('single_body', False), ('multiple_bodies', True)):
            try:
                probes[name] = motion_inventory(scene, references)['state']
            except (ArithmeticError, RuntimeError, ImportError):
                probes[name] = 'unverified'
    return scene_inventory(program, evidence, receipt, probes=probes)
