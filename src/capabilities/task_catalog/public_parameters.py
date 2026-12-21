"""Render template parameters consistently for public question text."""


# 将结构化公开参数转换为适合题目展示的文字。
def public_value(value):
    """Render structured public parameters without Python/JSON serialization."""
    if isinstance(value, dict):
        return '；'.join(f'{key}：{public_value(child)}' for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return '、'.join(public_value(child) for child in value)
    if isinstance(value, bool):
        return '是' if value else '否'
    return str(value)
