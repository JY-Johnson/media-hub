"""Declarative async REST adapter (submit -> persist task_id -> poll -> download)."""

from __future__ import annotations

import datetime as dt
import time
from typing import Any

from utils import (
    ApiError,
    append_history,
    build_auth_headers,
    deep_merge_dicts,
    download_file,
    ensure_output_dir,
    extract_path,
    find_template_vars,
    http_json,
    join_url,
    normalize_media_list,
    read_history,
    redact_headers,
    render_template,
    resolve_env_placeholders,
    resolve_media_input,
    resolve_media_inputs,
    save_base64_data,
    summarize_payload_for_dry_run,
)


def _pick(val: Any, default: Any) -> Any:
    return val if val is not None else default


def _normalize_string_list(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        items: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                items.append(item.strip())
            elif isinstance(item, dict) and item.get("url"):
                items.append(str(item["url"]).strip())
            elif isinstance(item, dict) and item.get("b64_json"):
                items.append(str(item["b64_json"]).strip())
        return items
    return []


def _lookup_submitted_model(history_file: str | None, provider_id: str | None, task_id: str) -> str | None:
    if not history_file or not provider_id:
        return None
    matches = read_history(history_file, limit=1, provider=provider_id, task_id=task_id)
    if matches and matches[0].get("model"):
        return str(matches[0]["model"])
    return None


def check_status(
    provider_cfg: dict[str, Any],
    task_id: str,
    context: dict[str, Any],
    model_override: str | None = None,
) -> dict[str, Any]:
    """Query the current status of an async task once without blocking."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    poll_cfg = resolved.get("poll") or {}
    timeout = int(context.get("timeout_sec", 120))

    model = model_override or _lookup_submitted_model(
        context.get("history_file"), context.get("provider_id"), task_id
    ) or resolved.get("model")
    vars_map = {"task_id": task_id, "model": model}
    headers = build_auth_headers(resolved, env, extra_headers=poll_cfg.get("extra_headers"), template_vars=vars_map)
    path = render_template(poll_cfg.get("path", ""), vars_map)
    url = join_url(resolved["base_url"], path)
    method = poll_cfg.get("method", "GET")
    body = None
    if poll_cfg.get("body_template") is not None:
        body = render_template(poll_cfg["body_template"], vars_map, omit_empty=True)

    raw = http_json(
        method,
        url,
        headers=headers,
        json_body=body,
        timeout=timeout,
        max_retries=2,
        retry_statuses=(429, 500, 502, 503, 504),
        retry_network=True,
    )
    status_val = str(extract_path(raw, poll_cfg.get("status_path")) or "unknown")
    done_values = {str(v) for v in (poll_cfg.get("done_values") or ["succeeded", "completed", "SUCCESS", "done"])}
    fail_values = {str(v) for v in (poll_cfg.get("fail_values") or ["failed", "error", "FAILED", "cancelled"])}

    if status_val in done_values:
        result_payload = raw
        result_url: str | None = None
        if poll_cfg.get("result_url_path"):
            extracted_url = extract_path(raw, poll_cfg.get("result_url_path"))
            if isinstance(extracted_url, str) and extracted_url.strip():
                result_url = join_url(resolved["base_url"], extracted_url.strip())
        elif poll_cfg.get("result_path"):
            rendered_result_path = render_template(poll_cfg.get("result_path"), vars_map)
            if rendered_result_path:
                result_url = join_url(resolved["base_url"], str(rendered_result_path))

        if result_url:
            result_payload = http_json(
                poll_cfg.get("result_method", "GET"),
                result_url,
                headers=headers,
                timeout=timeout,
                max_retries=2,
                retry_statuses=(429, 500, 502, 503, 504),
                retry_network=True,
            )

        urls = _normalize_string_list(extract_path(result_payload, poll_cfg.get("output_urls_path")))
        b64s = _normalize_string_list(extract_path(result_payload, poll_cfg.get("output_b64_path")))
        return {
            "state": "completed",
            "remote_status": status_val,
            "output_urls": urls,
            "output_b64": b64s,
            "raw": result_payload,
        }
    if status_val in fail_values:
        err_detail = extract_path(raw, poll_cfg.get("error_path")) or raw
        return {"state": "failed", "remote_status": status_val, "error": err_detail, "raw": raw}
    return {"state": "running", "remote_status": status_val, "output_urls": [], "output_b64": [], "raw": raw}


def wait_for_task(
    provider_cfg: dict[str, Any],
    task_id: str,
    params: dict[str, Any],
    context: dict[str, Any],
) -> dict[str, Any]:
    """Poll an async task until completion, failure, or poll timeout."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    poll_cfg = resolved.get("poll") or {}
    interval = float(poll_cfg.get("interval_sec", 5))
    max_wait = float(_pick(params.get("wait_timeout"), poll_cfg.get("timeout_sec", 600)))
    max_consecutive_errors = int(poll_cfg.get("max_consecutive_errors", 3))
    output_grace_polls = int(poll_cfg.get("output_grace_polls", 6))
    timeout = int(context.get("timeout_sec", 120))
    download_timeout = int(
        poll_cfg.get("download_timeout_sec")
        or resolved.get("download_timeout_sec")
        or (max(timeout, 300) if resolved.get("type") == "video" else max(timeout, 180))
    )
    deadline = time.monotonic() + max_wait
    default_ext = ".mp4" if resolved.get("type") == "video" else ".png"
    model_override = params.get("model")

    consecutive_errors = 0
    empty_done_polls = 0
    last_remote_status = "unknown"

    while True:
        try:
            result = check_status(resolved, task_id, context, model_override=model_override)
            consecutive_errors = 0
            last_remote_status = result.get("remote_status", "unknown")
        except ApiError as exc:
            is_transient = exc.status_code is None or exc.status_code in (429, 500, 502, 503, 504)
            consecutive_errors += 1
            if not is_transient or consecutive_errors > max_consecutive_errors:
                raise
            if time.monotonic() >= deadline:
                append_history(
                    context["history_file"],
                    {
                        "task_id": task_id,
                        "provider": context["provider_id"],
                        "status": "running",
                        "remote_status": last_remote_status,
                        "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    },
                )
                return {
                    "status": "running",
                    "task_id": task_id,
                    "outputs": [],
                    "remote_status": last_remote_status,
                    "message": "Polling timed out after transient errors; task may still be running. Resume with 'wait --task-id'.",
                }
            time.sleep(min(interval, max(0.1, deadline - time.monotonic())))
            continue

        if result["state"] == "completed":
            output_urls = result.get("output_urls") or []
            output_b64 = result.get("output_b64") or []
            if not output_urls and not output_b64:
                empty_done_polls += 1
                if empty_done_polls <= output_grace_polls and time.monotonic() < deadline:
                    time.sleep(min(interval, max(0.1, deadline - time.monotonic())))
                    continue
                raise ApiError(f"Task {task_id} completed but no output URL or base64 found: {result['raw']}")

            out_target = ensure_output_dir(context["output_dir"], params.get("out"))
            dl_headers = None
            if poll_cfg.get("download_auth") or resolved.get("download_auth"):
                dl_headers = build_auth_headers(resolved, env, extra_headers=poll_cfg.get("download_headers"))
            elif poll_cfg.get("download_headers"):
                dl_headers = {str(k): str(resolve_env_placeholders(v, env)) for k, v in poll_cfg["download_headers"].items()}

            saved: list[str] = []
            idx = 1
            for u in output_urls:
                saved.append(
                    str(
                        download_file(
                            u,
                            out_target,
                            prefix=context["provider_id"],
                            index=idx,
                            default_ext=default_ext,
                            headers=dl_headers,
                            timeout=download_timeout,
                        )
                    )
                )
                idx += 1
            for b64_item in output_b64:
                saved.append(
                    str(
                        save_base64_data(
                            b64_item,
                            out_target,
                            prefix=context["provider_id"],
                            index=idx,
                            default_ext=default_ext,
                        )
                    )
                )
                idx += 1

            if not saved:
                raise ApiError(f"Task {task_id} completed but no output URL or base64 found: {result['raw']}")

            append_history(
                context["history_file"],
                {
                    "task_id": task_id,
                    "provider": context["provider_id"],
                    "status": "completed",
                    "outputs": saved,
                    "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
            )
            return {
                "status": "completed",
                "task_id": task_id,
                "outputs": saved,
                "raw": result["raw"],
            }

        if result["state"] == "failed":
            append_history(
                context["history_file"],
                {
                    "task_id": task_id,
                    "provider": context["provider_id"],
                    "status": "failed",
                    "remote_status": result["remote_status"],
                    "error": result["error"],
                    "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
            )
            raise ApiError(f"Async task {task_id} failed ({result['remote_status']}): {result['error']}")

        if time.monotonic() >= deadline:
            append_history(
                context["history_file"],
                {
                    "task_id": task_id,
                    "provider": context["provider_id"],
                    "status": "running",
                    "remote_status": result["remote_status"],
                    "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                },
            )
            return {
                "status": "running",
                "task_id": task_id,
                "outputs": [],
                "remote_status": result["remote_status"],
                "message": "Polling timed out; task is still running. Resume with 'wait --task-id'.",
            }
        time.sleep(min(interval, max(0.1, deadline - time.monotonic())))


def run(provider_cfg: dict[str, Any], params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Submit an async task, persist task_id immediately, and poll if wait=True."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    submit_cfg = resolved.get("submit") or {}
    poll_cfg = resolved.get("poll") or {}
    defaults = resolved.get("defaults") or {}
    base_url = resolved.get("base_url", "").strip()
    if not base_url:
        raise ApiError("Provider base_url is empty")

    img_mode = resolved.get("image_input_mode", "base64_data_url")
    raw_images = normalize_media_list(params.get("image"))
    resolved_images = resolve_media_inputs(raw_images, mode=img_mode)
    first_frame_src = params.get("first_frame") or (raw_images[0] if raw_images else None)
    first_frame = resolve_media_input(first_frame_src, mode=img_mode)
    last_frame = resolve_media_input(params.get("last_frame"), mode=img_mode)
    mask_val = resolve_media_input(params.get("mask"), mode=img_mode)

    extra_params = params.get("extra_params") or {}
    variables: dict[str, Any] = {
        "model": _pick(params.get("model"), resolved.get("model")),
        "prompt": params.get("prompt"),
        "image": first_frame,
        "images": resolved_images or None,
        "first_frame": first_frame,
        "last_frame": last_frame,
        "mask": mask_val,
        "aspect_ratio": _pick(params.get("aspect_ratio"), defaults.get("aspect_ratio")),
        "duration": _pick(params.get("duration"), defaults.get("duration")),
        "resolution": _pick(params.get("resolution"), defaults.get("resolution")),
        "size": _pick(params.get("size"), defaults.get("size")),
        "n": _pick(params.get("n"), defaults.get("n")),
        "quality": _pick(params.get("quality"), defaults.get("quality")),
    }
    variables.update(extra_params)

    headers = build_auth_headers(resolved, env, extra_headers=submit_cfg.get("extra_headers"), template_vars=variables)
    method = submit_cfg.get("method", "POST")
    path = render_template(submit_cfg.get("path", ""), variables)
    url = join_url(base_url, path)
    omit_empty = bool(submit_cfg.get("omit_empty", True))
    body_template = submit_cfg.get("body_template") or {}
    body = render_template(body_template, variables, omit_empty=omit_empty)

    referenced_vars = (
        find_template_vars(submit_cfg.get("path", ""))
        | find_template_vars(submit_cfg.get("extra_headers") or {})
        | find_template_vars(body_template)
        | find_template_vars(resolved.get("extra_body") or {})
    )
    extra_body = render_template(resolved.get("extra_body") or {}, variables, omit_empty=omit_empty)
    if isinstance(body, dict) and isinstance(extra_body, dict) and extra_body:
        body = deep_merge_dicts(body, extra_body)
    if isinstance(body, dict) and extra_params:
        unconsumed = {k: v for k, v in extra_params.items() if k not in referenced_vars}
        if unconsumed:
            body = deep_merge_dicts(body, unconsumed)

    if params.get("dry_run"):
        poll_path = render_template(poll_cfg.get("path", ""), {"task_id": "<task_id>", "model": variables["model"]})
        return {
            "status": "dry_run",
            "outputs": [],
            "task_id": None,
            "request": {
                "method": method,
                "url": url,
                "content_type": "application/json",
                "headers": redact_headers(headers),
                "body": summarize_payload_for_dry_run(body),
                "poll_method": poll_cfg.get("method", "GET"),
                "poll_url": join_url(base_url, poll_path) if poll_path else None,
            },
        }

    timeout = int(context.get("timeout_sec", 120))
    # Never auto-retry POST submit on 5xx/network errors (only 429) to prevent duplicate billing.
    raw_submit = http_json(method, url, headers=headers, json_body=body, timeout=timeout)
    task_id = extract_path(raw_submit, submit_cfg.get("task_id_path", "task_id"))
    if not task_id:
        raise ApiError(f"Submit response missing task_id at '{submit_cfg.get('task_id_path')}': {raw_submit}")
    task_id = str(task_id)

    append_history(
        context["history_file"],
        {
            "task_id": task_id,
            "provider": context["provider_id"],
            "model": variables["model"],
            "type": resolved.get("type"),
            "prompt": params.get("prompt"),
            "status": "submitted",
            "submitted_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        },
    )

    if params.get("no_wait"):
        return {
            "status": "submitted",
            "task_id": task_id,
            "model": variables["model"],
            "outputs": [],
            "raw": raw_submit,
        }
    res = wait_for_task(resolved, task_id, {**params, "model": variables["model"]}, context)
    res["model"] = variables["model"]
    return res
