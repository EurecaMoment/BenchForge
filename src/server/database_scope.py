"""Bind Host helper commands to the same database as production tools."""

from contextlib import nullcontext
import os

from database.config import configured_database_url, database_context
from service_access.runtime_config import optional_service_config


# Bind the configuration-specified database for command-line invocations; retain the current context if no configuration is provided.
def command_database(config_path):
    config_path = config_path or os.environ.get("BENCHFORGE_SERVICE_CONFIG")
    if not config_path:
        return nullcontext()
    config = optional_service_config(config_path)
    url = configured_database_url(config)
    return database_context(url) if url else nullcontext()
