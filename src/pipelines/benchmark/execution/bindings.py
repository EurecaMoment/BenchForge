"""Resolve explicit pipeline input and prior-step references."""


def binding_roots(value):
    """Return referenced step names in their first-occurrence order."""
    if isinstance(value, str) and value.startswith('$'):
        root = value[1:].split('.', 1)[0]
        return [root] if root else []
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return []
    return list(dict.fromkeys(root for child in children for root in binding_roots(child)))


class MissingBinding(ValueError):
    pass

# Recursively resolve environment binding references starting with a dollar sign, supporting array indices and explicitly reporting missing bindings.
def bind(value, environment):
    if isinstance(value, str) and value.startswith('$'):
        current = environment
        for key in value[1:].split('.'):
            if isinstance(current, list):
                try:
                    current = current[int(key)]
                except (ValueError, IndexError):
                    raise MissingBinding(value) from None
                continue
            if not isinstance(current, dict) or key not in current:
                raise MissingBinding(value)
            current = current[key]
        return current
    if isinstance(value, list):
        return [bind(v, environment) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            try:
                result[key] = bind(child, environment)
            except MissingBinding:
                if key not in ('evidence', 'capture_options', 'preserve_source_splits'):
                    raise
        return result
    return value
