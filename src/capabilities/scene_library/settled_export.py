"""Reconcile a missing export binding against the accepted capture's own settled job."""
import json
import re


def settled_export(directory, receipt):
    versions = receipt['evidence_versions']
    if 'capture/scene.usdc' in versions or 'capture/native_geometry.usdc' in versions:
        return None
    frozen = versions.get('capture/evidence.json')
    layer = directory / 'capture/scene.usdc'
    if not frozen or not layer.is_file() or layer.resolve() != layer:
        return None
    evidence = json.loads((directory / 'capture/evidence.json').read_bytes())
    if (evidence.get('native_geometry_export') is not None or not evidence.get('session_id')
            or not receipt.get('capture_token') or evidence.get('token') != receipt['capture_token']
            or evidence.get('mode') not in ('persistent_scene', 'shared_snapshot')
            or evidence.get('capture_scope', {}).get('scene_export_requested') is not True):
        return None
    info = layer.stat()
    if not info.st_size or info.st_mtime_ns > frozen[1]:
        return None
    for path in directory.glob('isaac_sim/attempt_*/jobs/export/receipt.json'):
        if path.resolve() != path or path.stat().st_mtime_ns > frozen[1]:
            continue
        try:
            job = json.loads(path.read_bytes())
            result = job['result']
            if (job['operation'] != 'extension.scene.export' or job['state'] != 'SUCCEEDED'
                    or not job['job_id'] or job['job_id'] not in evidence.get('job_ids', ())
                    or result['session_id'] != evidence['session_id']):
                continue
            candidates = [item for item in job['artifacts'] if item['name'] == layer.name]
            if len(candidates) != 1:
                continue
            artifact = candidates[0]
            identifier = artifact['artifact_id']
            if (not re.fullmatch('[a-zA-Z0-9_-]+', identifier) or result['scene'] != 'artifact://' + identifier
                    or int(artifact['size_bytes']) != info.st_size):
                continue
            original = path.parent / 'artifacts' / identifier / layer.name
            if original.resolve() == original and original.samefile(layer):
                return {'file': str(layer), 'job_id': job['job_id'], 'artifact_id': identifier,
                        'version': [info.st_size, info.st_mtime_ns]}
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None
