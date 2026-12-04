"""Adapter for /v1/chat/completions endpoints that return generated images."""

from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

from utils import (
    ApiError,
    build_auth_headers,
    deep_merge_dicts,
    download_file,
    ensure_output_dir,
    http_json,
    join_url,
    normalize_media_list,
    redact_headers,
    render_template,
    resolve_env_placeholders,
    resolve_media_inputs,
    save_base64_data,
    summarize_payload_for_dry_run,
)

MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
DATA_URI_RE = re.compile(r"(data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=\r\n]+)")
HTTP_URL_RE = re.compile(r"(https?://[^\s\"'<>]+)")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif"}


def _clean_url(url: str) -> str:
    return url.strip().rstrip(".,;:!?)'\"]}>")


def _looks_like_image_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    ext = Path(parsed.path).suffix.lower()
    if ext in IMAGE_EXTS:
        return True
    lowered = url.lower()
    return any(tok in lowered for tok in ("image", "img", "cdn", "storage", "blob", "oaidalle", "media"))


def _extract_from_text(text: str) -> list[str]:
    md_hits = [_clean_url(u) for u in MD_IMAGE_RE.findall(text)]
    if md_hits:
        return [u for u in md_hits if u]

    data_uris = [re.sub(r"\s+", "", u) for u in DATA_URI_RE.findall(text)]
    if data_uris:
        return data_uris

    raw_urls = [_clean_url(u) for u in HTTP_URL_RE.findall(text)]
    raw_urls = [u for u in raw_urls if u]
    image_like = [u for u in raw_urls if _looks_like_image_url(u)]
    return image_like if image_like else raw_urls


def _extract_candidate_items(raw: dict[str, Any]) -> list[tuple[str, str]]:
    """Return ordered deduplicated list of (kind, payload) where kind is 'url' or 'b64'."""
    items: list[tuple[str, str]] = []
    for choice in raw.get("choices") or []:
        msg = choice.get("message") or {}
        structured: list[tuple[str, str]] = []
        text_chunks: list[str] = []

        for img in msg.get("images") or []:
            if isinstance(img, str):
                structured.append(("url", img.strip()))
            elif isinstance(img, dict):
                if img.get("b64_json"):
                    structured.append(("b64", str(img["b64_json"])))
                else:
                    url = (img.get("image_url") or {}).get("url") or img.get("url")
                    if url:
                        structured.append(("url", str(url).strip()))

        content = msg.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "image_url":
                    url = (part.get("image_url") or {}).get("url")
                    if url:
                        structured.append(("url", str(url).strip()))
                elif part.get("inline_data") and isinstance(part["inline_data"], dict):
                    idata = part["inline_data"]
                    if idata.get("data"):
                        mime = idata.get("mime_type") or "image/png"
                        structured.append(("url", f"data:{mime};base64,{idata['data']}"))
                elif isinstance(part.get("text"), str):
                    text_chunks.append(part["text"])
        elif isinstance(content, str):
            text_chunks.append(content)

        if structured:
            items.extend(structured)
        else:
            for chunk in text_chunks:
                for u in _extract_from_text(chunk):
                    items.append(("url", u))

    return list(dict.fromkeys(items))


def run(provider_cfg: dict[str, Any], params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Send a chat completion request and extract generated image URLs/data URIs."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    base_url = resolved.get("base_url", "").strip()
    if not base_url:
        raise ApiError("Provider base_url is empty")

    headers = build_auth_headers(resolved, env)
    endpoint = (resolved.get("endpoints") or {}).get("chat", "/v1/chat/completions")
    defaults = resolved.get("defaults") or {}
    url = join_url(base_url, endpoint)
    model = params.get("model") or resolved.get("model")
    timeout = int(context.get("timeout_sec", 120))
    download_timeout = int(resolved.get("download_timeout_sec", max(timeout, 180)))

    image_inputs = normalize_media_list(params.get("image"))
    content: Any
    if image_inputs:
        resolved_imgs = resolve_media_inputs(image_inputs, mode=resolved.get("image_input_mode", "base64_data_url"))
        parts: list[dict[str, Any]] = [{"type": "text", "text": params["prompt"]}]
        for img_url in resolved_imgs:
            parts.append({"type": "image_url", "image_url": {"url": img_url}})
        content = parts
    else:
        content = params["prompt"]

    template_vars = {
        "model": model,
        "prompt": params.get("prompt"),
        "size": params.get("size") if params.get("size") is not None else defaults.get("size"),
        "aspect_ratio": params.get("aspect_ratio") if params.get("aspect_ratio") is not None else defaults.get("aspect_ratio"),
        "n": params.get("n") if params.get("n") is not None else defaults.get("n"),
        "quality": params.get("quality") if params.get("quality") is not None else defaults.get("quality"),
    }
    extra_body = render_template(resolved.get("extra_body") or {}, template_vars, omit_empty=True)
    extra_params = params.get("extra_params") or {}

    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
    }
    if isinstance(extra_body, dict) and extra_body:
        body = deep_merge_dicts(body, extra_body)
    if extra_params:
        body = deep_merge_dicts(body, extra_params)

    if params.get("dry_run"):
        return {
            "status": "dry_run",
            "outputs": [],
            "task_id": None,
            "request": {
                "method": "POST",
                "url": url,
                "content_type": "application/json",
                "headers": redact_headers(headers),
                "body": summarize_payload_for_dry_run(body),
            },
        }

    raw = http_json("POST", url, headers=headers, json_body=body, timeout=timeout)
    candidates = _extract_candidate_items(raw)
    if not candidates:
        raise ApiError(f"Could not locate any image URL or base64 data in chat response: {raw}")

    out_target = ensure_output_dir(context["output_dir"], params.get("out"))
    dl_headers = headers if resolved.get("download_auth") else None
    saved: list[str] = []
    for idx, (kind, payload) in enumerate(candidates, start=1):
        if kind == "b64":
            path = save_base64_data(payload, out_target, prefix=context["provider_id"], index=idx, default_ext=".png")
        else:
            path = download_file(
                payload,
                out_target,
                prefix=context["provider_id"],
                index=idx,
                default_ext=".png",
                headers=dl_headers,
                timeout=download_timeout,
            )
        saved.append(str(path))

    return {
        "status": "completed",
        "outputs": saved,
        "task_id": None,
        "model": model,
        "raw": raw,
    }
