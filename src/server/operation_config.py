"""Compose provider configuration and the shared service database at CLI entry."""

import os

from database.config import configured_database_url
from service_access.runtime_config import load_service_config, read_json


# Merge operation and reference service configurations, completing database and artifact locations and resolving model settings.
def load_operation_config(path=None):
    config = read_json(path) if path else {}
    service_path = os.environ.get("BENCHFORGE_SERVICE_CONFIG")
    if path and config.get("service_config"):
        service = load_service_config(path, required_tokens=())
        config["database_url"] = service["database_url"]
    elif service_path:
        service = load_service_config(service_path, required_tokens=())
        config["database_url"] = configured_database_url(config) or service["database_url"]
    else:
        return config
    if service.get('artifacts'):
        config['artifacts'] = service['artifacts']
    # CLI simulator tools must see exactly the grants configured at service
    # startup even when the model provider already supplies database locations.
    for field in ('scene_acceptance_read_grants', 'scene_operation_grants'):
        config[field] = service.get(field, [])
    return config
