"""Idempotent publication of generated assets."""
import json

# 恢复已完成的工作阶段时复用既有登记身份，避免重复发布资产。
def _published(tools, spec, work, source, frame, provenance, status, image=None, mask=None, **options):
    """Retain registration identity when a completed worker stage is resumed."""
    work.mkdir(parents=True, exist_ok=True)
    receipt = work / 'asset_ref.json'
    if receipt.is_file():
        result = json.loads(receipt.read_text(encoding='utf8'))
        tools.asset_path(result['asset_id'], 'asset.glb' if result.get('mesh_storage') else 'mesh.json')
        return result
    return tools._publish(spec, work, source, frame, provenance, status, image, mask, **options)
