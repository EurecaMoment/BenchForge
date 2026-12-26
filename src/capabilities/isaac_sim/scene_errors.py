"""Shared Isaac scene contract errors."""

class UnsupportedScene(ValueError):
    """An explicit requirement has no faithful SceneProgram adapter mapping."""
    code = 'unsupported_scene'

    # Save structured unsupported questions and construct scenario capability exceptions.
    def __init__(self, message, *, issues=()):
        self.issues = list(issues)
        super().__init__(message)
