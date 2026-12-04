"""Adapter registry for Media Hub."""

from __future__ import annotations

from typing import Any

from adapters import async_rest, cli_bridge, custom, openai_chat, openai_images
from utils import ApiError

ADAPTERS = {
    "openai_images": openai_images,
    "openai_chat": openai_chat,
    "async_rest": async_rest,
    "cli_bridge": cli_bridge,
    "custom": custom,
}


def get_adapter(protocol: str) -> Any:
    """Return the adapter module matching a provider protocol."""
    adapter = ADAPTERS.get(protocol)
    if adapter is None:
        raise ApiError(f"Unsupported provider protocol: {protocol}")
    return adapter
