"""Plugin loader for custom Python provider adapters under scripts/adapters/custom/."""

from __future__ import annotations

import importlib
from typing import Any

from utils import ApiError


def _load_module(provider_cfg: dict[str, Any]) -> Any:
    adapter_name = provider_cfg.get("adapter")
    if not adapter_name:
        raise ApiError("Custom protocol provider must specify 'adapter' name in providers.yaml")
    try:
        return importlib.import_module(f"adapters.custom.{adapter_name}")
    except ModuleNotFoundError as exc:
        raise ApiError(f"Custom adapter module 'adapters.custom.{adapter_name}' not found") from exc


def run(provider_cfg: dict[str, Any], params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Delegate execution to adapters.custom.<adapter_name>.run."""
    module = _load_module(provider_cfg)
    if not hasattr(module, "run"):
        raise ApiError(
            f"Custom adapter '{provider_cfg.get('adapter')}' must define a run(provider_cfg, params, context) function"
        )
    return module.run(provider_cfg, params, context)


def check_status(provider_cfg: dict[str, Any], task_id: str, context: dict[str, Any]) -> dict[str, Any]:
    """Delegate status check to custom adapter if it implements check_status."""
    module = _load_module(provider_cfg)
    if not hasattr(module, "check_status"):
        raise ApiError(f"Custom adapter '{provider_cfg.get('adapter')}' does not support 'status'.")
    return module.check_status(provider_cfg, task_id, context)


def wait_for_task(
    provider_cfg: dict[str, Any],
    task_id: str,
    params: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Delegate async wait to custom adapter if it implements wait_for_task."""
    module = _load_module(provider_cfg)
    if not hasattr(module, "wait_for_task"):
        raise ApiError(f"Custom adapter '{provider_cfg.get('adapter')}' does not support 'wait'.")
    return module.wait_for_task(provider_cfg, task_id, params, context)
