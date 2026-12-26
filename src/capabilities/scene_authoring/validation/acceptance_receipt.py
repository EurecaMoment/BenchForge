"""Verify saved production approval and its frozen capture artifacts."""
import json
from pathlib import Path

from capabilities.scene_authoring.validation.policy import policy_for
from capabilities.scene_authoring.validation.evidence_versions import (
    verify_capture_versions as verify_capture_versions,
    verify_published_artifacts,
)


# Require existing passed production acceptances for the scenario and verify that brief and frozen evidence versions remain valid.
def require_accepted(root, directory, execution_mode=None):
    policy = policy_for(root) if execution_mode is None else policy_for(root, execution_mode)
    if not policy:return
    directory=Path(directory).absolute()
    file=directory/'scene_acceptance.json'
    receipt=json.loads(file.read_text(encoding='utf-8')) if file.is_file() else {}
    if receipt.get('passed') is not True or receipt.get('enforced') is not True:
        raise ValueError('Scene has no passing physical and life acceptance; do not export, select or mark complete')
    if policy.get('require_scene_brief') and not receipt.get('scene_brief'):
        raise ValueError('Scene has no saved brief and capture alignment acceptance')
    verify_published_artifacts(directory, receipt.get('evidence_versions'), receipt.get('artifact_integrity'))
    for declaration in (receipt.get('geometry_exception'), receipt.get('scene_brief')):
        if not declaration:continue
        plan=Path(declaration['plan_path'])
        if not plan.is_file() or declaration.get('plan_version')!=[plan.stat().st_size,plan.stat().st_mtime_ns]:
            raise ValueError('Declared scene simplification changed; review the new plan and capture again')
    for name,version in receipt.get('mesh_versions',{}).items():
        path=Path(name)
        if not path.is_file() or [path.stat().st_size,path.stat().st_mtime_ns]!=version:
            raise ValueError('Transported mesh changed since acceptance; recapture before production')
