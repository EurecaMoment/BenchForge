"""Shared Isaac scene contract errors."""

class UnsupportedScene(ValueError):
    """An explicit requirement has no faithful SceneProgram adapter mapping."""
    code = 'unsupported_scene'

    # 保存结构化的不支持问题，并构建场景能力异常。
    def __init__(self, message, *, issues=()):
        self.issues = list(issues)
        super().__init__(message)
