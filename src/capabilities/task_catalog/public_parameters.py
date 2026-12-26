"""Render template parameters consistently for public question text."""


# Convert structured public parameters into text suitable for task display.
def public_value(value):
    """Render structured public parameters without Python/JSON serialization."""
    if isinstance(value, dict):
        return '; '.join(f'{key}: {public_value(child)}' for key, child in value.items())
    if isinstance(value, (list, tuple)):
        return ', '.join(public_value(child) for child in value)
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    return str(value)
