# Copyright 2024 Canonical Ltd.
# See LICENSE file for licensing details.

"""Keep DataHub's garbage collection ingestion source runnable."""

import json
import logging
from typing import Any, Dict, List, Tuple

import graphql
import literals
import services
from relations.trino import PROXY_ENV_KEYS

logger = logging.getLogger(__name__)


def _with_proxy_env_vars(extra_args: List[Dict[str, str]]) -> Tuple[List[Dict[str, str]], bool]:
    """Return the source's extraArgs with the actions service's proxy variables set.

    The executor installs the source's venv with only the extra_env_vars in its
    environment, so the proxy the charm sets on the actions service does not
    reach the install otherwise. Other entries and variables are left as they are.

    Args:
        extra_args: The source's extraArgs entries.

    Returns:
        The updated entries, and whether any variable changed.
    """
    desired = services.compile_standard_proxy_environment(extra_no_proxy_hosts=["localhost"])
    updated_args = [dict(entry) for entry in extra_args]
    for entry in updated_args:
        if entry.get("key") != "extra_env_vars":
            continue
        try:
            env_vars = json.loads(entry.get("value") or "{}")
        except (json.JSONDecodeError, TypeError):
            env_vars = {}
        if not isinstance(env_vars, dict):
            env_vars = {}
        updated = {**env_vars, **desired}
        for key in PROXY_ENV_KEYS:
            if key not in desired:
                updated.pop(key, None)
        if updated == env_vars:
            return updated_args, False
        entry["value"] = json.dumps(updated)
        return updated_args, True
    if not desired:
        return updated_args, False
    return [*updated_args, {"key": "extra_env_vars", "value": json.dumps(desired)}], True


def reconcile_gc_source(system_client_id: str, system_client_secret: str) -> bool:
    """Fix the proxy variables and CLI version of the `datahub-gc` ingestion source.

    The bootstrap template writes the source with no extra_env_vars and an
    empty `version`, which the executor turns into the unsatisfiable
    requirement `acryl-datahub[datahub-gc]==`. The empty version is removed so
    GMS sends its default CLI version. Everything else, including
    `source.type`, is sent back unchanged because the update replaces the
    whole source definition.

    Args:
        system_client_id: DataHub system client identifier.
        system_client_secret: DataHub system client secret.

    Returns:
        True if an update was sent, False if the source is absent or already current.
    """
    credentials = f"{system_client_id}:{system_client_secret}"
    urn = literals.GC_INGESTION_SOURCE_URN
    source = graphql.get_ingestion_source(credentials, urn, auth_scheme="Basic")
    if source is None:
        logger.debug("Ingestion source '%s' does not exist, nothing to reconcile", urn)
        return False

    config = source.get("config") or {}
    extra_args = [{"key": arg["key"], "value": arg["value"]} for arg in config.get("extraArgs") or []]
    extra_args, env_changed = _with_proxy_env_vars(extra_args)
    version = config.get("version")
    if not env_changed and version != "":
        return False

    config_input: Dict[str, Any] = {
        "recipe": config["recipe"],
        "executorId": config.get("executorId") or literals.DEFAULT_EXECUTOR_ID,
        "extraArgs": extra_args,
    }
    if version:
        config_input["version"] = version
    if config.get("debugMode") is not None:
        config_input["debugMode"] = config["debugMode"]

    input_data: Dict[str, Any] = {
        "name": source["name"],
        "type": source["type"],
        "config": config_input,
    }
    schedule = source.get("schedule")
    if schedule:
        input_data["schedule"] = {
            "interval": schedule["interval"],
            "timezone": schedule.get("timezone") or "UTC",
        }
    if source.get("source"):
        input_data["source"] = {"type": source["source"]["type"]}

    graphql.update_ingestion_source(credentials, urn, input_data, auth_scheme="Basic")
    return True
