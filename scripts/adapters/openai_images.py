"""Adapter for OpenAI-compatible /v1/images/generations and /v1/images/edits endpoints."""

from __future__ import annotations

import tempfile
import uuid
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
    materialize_local_file,
    normalize_media_list,
    redact_headers,
    render_template,
    resolve_env_placeholders,
    resolve_media_inputs,
    resolve_size_from_aspect_ratio,
    save_base64_data,
    summarize_payload_for_dry_run,
)


def _pick(val: Any, default: Any) -> Any:
    return val if val is not None else default


def run(provider_cfg: dict[str, Any], params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Execute synchronous image generation or editing."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    base_url = resolved.get("base_url", "").strip()
    if not base_url:
        raise ApiError("Provider base_url is empty")

    headers = build_auth_headers(resolved, env)
    idempotency_header = resolved.get("idempotency_header")
    if idempotency_header:
        headers.setdefault(str(idempotency_header), str(uuid.uuid4()))
    endpoints = resolved.get("endpoints") or {}
    defaults = resolved.get("defaults") or {}
    timeout = int(context.get("timeout_sec", 120))
    download_timeout = int(resolved.get("download_timeout_sec", max(timeout, 180)))
    model = _pick(params.get("model"), resolved.get("model"))
    aspect_ratio = _pick(params.get("aspect_ratio"), defaults.get("aspect_ratio"))
    size = resolve_size_from_aspect_ratio(params.get("size"), params.get("aspect_ratio"), resolved)
    n_val = _pick(params.get("n"), defaults.get("n"))
    quality = _pick(params.get("quality"), defaults.get("quality"))
    response_format = defaults.get("response_format")

    template_vars = {
        "model": model,
        "prompt": params.get("prompt"),
        "size": size,
        "aspect_ratio": aspect_ratio,
        "n": n_val,
        "quality": quality,
    }
    extra_body = render_template(resolved.get("extra_body") or {}, template_vars, omit_empty=True)
    extra_params = params.get("extra_params") or {}
    merged_extra = deep_merge_dicts(extra_body, extra_params) if isinstance(extra_body, dict) else dict(extra_params)

    image_inputs = normalize_media_list(params.get("image"))
    mask_input = params.get("mask")
    input_mode = resolved.get("image_input_mode", "multipart")
    is_dry_run = bool(params.get("dry_run"))

    if image_inputs and input_mode == "multipart":
        url = join_url(base_url, endpoints.get("edit", "/v1/images/edits"))
        fields: dict[str, Any] = {"prompt": params["prompt"]}
        if model:
            fields["model"] = model
        if size:
            fields["size"] = size
        if n_val is not None:
            fields["n"] = int(n_val)
        if quality:
            fields["quality"] = quality
        if response_format:
            fields["response_format"] = response_format
        for k, v in merged_extra.items():
            if v is not None:
                fields[k] = v

        if is_dry_run:
            return {
                "status": "dry_run",
                "outputs": [],
                "task_id": None,
                "request": {
                    "method": "POST",
                    "url": url,
                    "content_type": "multipart/form-data",
                    "headers": redact_headers(headers),
                    "fields": summarize_payload_for_dry_run(fields),
                    "files": {
                        "image[]" if len(image_inputs) > 1 else "image": image_inputs,
                        **({"mask": mask_input} if mask_input else {}),
                    },
                },
            }

        with tempfile.TemporaryDirectory(prefix="media_hub_upload_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            file_entries: list[tuple[str, Path]] = []
            field_name = "image[]" if len(image_inputs) > 1 else "image"
            for img_ref in image_inputs:
                file_entries.append((field_name, materialize_local_file(img_ref, tmp_path, timeout=timeout)))
            if mask_input:
                file_entries.append(("mask", materialize_local_file(mask_input, tmp_path, timeout=timeout)))

            raw = http_json(
                "POST",
                url,
                headers=headers,
                multipart_fields=fields,
                multipart_files=file_entries,
                timeout=timeout,
            )
    else:
        endpoint = (
            endpoints.get("edit", "/v1/images/edits")
            if image_inputs
            else endpoints.get("generate", "/v1/images/generations")
        )
        url = join_url(base_url, endpoint)
        body: dict[str, Any] = {"prompt": params["prompt"]}
        if model:
            body["model"] = model
        if size:
            body["size"] = size
        if n_val is not None:
            body["n"] = int(n_val)
        if quality:
            body["quality"] = quality
        if response_format:
            body["response_format"] = response_format
        if image_inputs:
            resolved_imgs = resolve_media_inputs(image_inputs, mode=input_mode if input_mode != "multipart" else "base64_data_url")
            body["image"] = resolved_imgs[0] if len(resolved_imgs) == 1 else resolved_imgs
        if mask_input:
            body["mask"] = resolve_media_inputs([mask_input], mode=input_mode if input_mode != "multipart" else "base64_data_url")[0]
        if merged_extra:
            body = deep_merge_dicts(body, merged_extra)

        if is_dry_run:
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

    out_target = ensure_output_dir(context["output_dir"], params.get("out"))
    dl_headers = headers if resolved.get("download_auth") else None
    saved: list[str] = []
    for idx, item in enumerate(raw.get("data") or [], start=1):
        if item.get("b64_json"):
            path = save_base64_data(item["b64_json"], out_target, prefix=context["provider_id"], index=idx, default_ext=".png")
            saved.append(str(path))
        elif item.get("url"):
            path = download_file(
                item["url"],
                out_target,
                prefix=context["provider_id"],
                index=idx,
                default_ext=".png",
                headers=dl_headers,
                timeout=download_timeout,
            )
            saved.append(str(path))

    if not saved:
        raise ApiError(f"No image data or url returned in response: {raw}")

    return {
        "status": "completed",
        "outputs": saved,
        "task_id": None,
        "model": model,
        "raw": raw,
    }
