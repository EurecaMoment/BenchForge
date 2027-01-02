"""Lightweight provider failure contracts shared by transports and orchestration."""

class ResourceWait(RuntimeError):
    """The configured provider has no capacity for the request yet."""


class CapacityRejected(ResourceWait):
    """HTTP 429 explicitly declined a new provider request."""


class GatewayUnavailable(RuntimeError):
    """A gateway returned an indeterminate response from its upstream."""


class RetainedJobUnavailable(ResourceWait, TimeoutError):
    """Status observation expired while the caller still owns a provider job ID."""


