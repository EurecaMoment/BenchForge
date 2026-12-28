"""A certified measurement cannot resolve a specific observation dependency."""


class EvidenceDependencyError(ValueError):
    def __init__(self, message, kind, **parameters):
        super().__init__(message)
        self.dependency = {'kind': kind, **parameters}


def evidence_finding(error):
    return {'dependency': error.dependency} if isinstance(error, EvidenceDependencyError) else {}
