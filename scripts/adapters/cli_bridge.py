"""Declarative external CLI bridge adapter for OAuth/local/vendor CLI tools."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from utils import (
    ApiError,
    _build_target_file,
    download_file,
    ensure_output_dir,
    extract_path,
    normalize_media_list,
    redact_headers,
    render_template,
    resolve_env_placeholders,
    resolve_media_input,
    resolve_media_inputs,
    resolve_size_from_aspect_ratio,
    save_base64_data,
)

MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".avif", ".mp4", ".mov", ".webm", ".mkv"}


def _pick(val: Any, default: Any) -> Any:
    return val if val is not None else default


def _resolve_binary(binary: str) -> str | None:
    if not binary:
        return None
    direct = Path(binary).expanduser()
    if direct.is_file():
        return str(direct.resolve())
    return shutil.which(binary)


def _parse_json_stdout(stdout: str) -> Any:
    text = stdout.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # Fallback: try parsing from the last '{' or '[' line for CLIs that emit preamble text.
    lines = text.splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        candidate = "\n".join(lines[idx:]).strip()
        if candidate.startswith(("{", "[")):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    return None


def _normalize_extracted(value: Any) -> list[str]:
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        items: list[str] = []
        for elem in value:
            if isinstance(elem, str) and elem.strip():
                items.append(elem.strip())
            elif isinstance(elem, dict):
                for key in ("path", "file", "url"):
                    if elem.get(key):
                        items.append(str(elem[key]).strip())
                        break
        return items
    return []


def _snapshot_dir(directory: Path) -> dict[Path, float]:
    if not directory.is_dir():
        return {}
    snap: dict[Path, float] = {}
    for entry in directory.iterdir():
        if entry.is_file() and entry.suffix.lower() in MEDIA_EXTS:
            try:
                snap[entry.resolve()] = entry.stat().st_mtime
            except OSError:
                continue
    return snap


def _build_argv(
    resolved_binary: str,
    cli_cfg: dict[str, Any],
    variables: dict[str, Any],
) -> list[str]:
    argv: list[str] = [resolved_binary]

    for arg_tpl in cli_cfg.get("args") or []:
        rendered = render_template(str(arg_tpl), variables, omit_empty=False)
        if rendered is None or str(rendered) == "":
            continue
        argv.append(str(rendered))

    optional_args = cli_cfg.get("optional_args") or {}
    if isinstance(optional_args, dict):
        for var_name, flag_tpls in optional_args.items():
            val = variables.get(var_name)
            if val is None or val == "" or val == []:
                continue
            tpl_list = flag_tpls if isinstance(flag_tpls, list) else [flag_tpls]
            values = val if isinstance(val, list) else [val]
            for item in values:
                if item is None or item == "":
                    continue
                local_vars = {**variables, var_name: item, "item": item}
                for tpl in tpl_list:
                    rendered = render_template(str(tpl), local_vars, omit_empty=False)
                    if rendered is not None and str(rendered) != "":
                        argv.append(str(rendered))
    return argv


def run(provider_cfg: dict[str, Any], params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    """Execute a declarative external CLI tool safely via subprocess (no shell)."""
    env = context["env"]
    resolved = resolve_env_placeholders(provider_cfg, env)
    cli_cfg = resolved.get("cli") or {}
    defaults = resolved.get("defaults") or {}

    raw_binary = str(cli_cfg.get("binary", "")).strip()
    if not raw_binary:
        raise ApiError("cli_bridge provider must specify 'cli.binary' in providers.yaml")

    resolved_binary = _resolve_binary(raw_binary)
    is_dry_run = bool(params.get("dry_run"))
    if not resolved_binary and not is_dry_run:
        raise ApiError(f"CLI binary '{raw_binary}' not found on PATH.")

    default_ext = ".mp4" if resolved.get("type") == "video" else ".png"
    out_spec = params.get("out")
    if is_dry_run:
        base_out = Path(out_spec).expanduser() if out_spec else (Path(context["output_dir"]).expanduser() / "dry-run")
        out_file = _build_target_file(base_out, context["provider_id"], 1, default_ext)
        out_target = base_out
    else:
        out_target = ensure_output_dir(context["output_dir"], out_spec)
        out_file = _build_target_file(out_target, context["provider_id"], 1, default_ext)
    out_dir = out_file.parent

    img_mode = resolved.get("image_input_mode", "path")
    raw_images = normalize_media_list(params.get("image"))
    resolved_images = resolve_media_inputs(raw_images, mode=img_mode)
    first_frame_src = params.get("first_frame") or (raw_images[0] if raw_images else None)
    first_frame = resolve_media_input(first_frame_src, mode=img_mode)
    last_frame = resolve_media_input(params.get("last_frame"), mode=img_mode)
    mask_val = resolve_media_input(params.get("mask"), mode=img_mode)

    model = _pick(params.get("model"), resolved.get("model"))
    aspect_ratio = _pick(params.get("aspect_ratio"), defaults.get("aspect_ratio"))
    size = resolve_size_from_aspect_ratio(params.get("size"), params.get("aspect_ratio"), resolved)
    extra_params = params.get("extra_params") or {}

    variables: dict[str, Any] = {
        "prompt": params.get("prompt"),
        "model": model,
        "image": resolved_images if len(resolved_images) > 1 else (resolved_images[0] if resolved_images else None),
        "images": resolved_images or None,
        "first_frame": first_frame,
        "last_frame": last_frame,
        "mask": mask_val,
        "size": size,
        "aspect_ratio": aspect_ratio,
        "duration": _pick(params.get("duration"), defaults.get("duration")),
        "resolution": _pick(params.get("resolution"), defaults.get("resolution")),
        "quality": _pick(params.get("quality"), defaults.get("quality")),
        "n": _pick(params.get("n"), defaults.get("n")),
        "out_file": str(out_file),
        "out_dir": str(out_dir),
    }
    variables.update(extra_params)

    cmd = _build_argv(resolved_binary or raw_binary, cli_cfg, variables)
    stdin_text: str | None = None
    if cli_cfg.get("stdin_template") is not None:
        rendered_stdin = render_template(str(cli_cfg["stdin_template"]), variables, omit_empty=False)
        stdin_text = "" if rendered_stdin is None else str(rendered_stdin)

    run_cwd = str(Path(cli_cfg["cwd"]).expanduser()) if cli_cfg.get("cwd") else None
    cli_env_overrides = {
        str(k): str(resolve_env_placeholders(v, env))
        for k, v in (cli_cfg.get("env") or {}).items()
    }

    if is_dry_run:
        return {
            "status": "dry_run",
            "outputs": [],
            "task_id": None,
            "request": {
                "binary": raw_binary,
                "binary_found": bool(resolved_binary),
                "command": cmd,
                "stdin": stdin_text,
                "cwd": run_cwd,
                "env": redact_headers(cli_env_overrides),
                "out_file": str(out_file),
                "out_dir": str(out_dir),
            },
        }

    out_dir.mkdir(parents=True, exist_ok=True)
    before_snap = _snapshot_dir(out_dir)
    out_file_before_mtime = out_file.stat().st_mtime if out_file.is_file() else None

    sub_env = dict(os.environ)
    sub_env.update(cli_env_overrides)
    timeout = int(cli_cfg.get("timeout_sec") or context.get("timeout_sec", 120))
    download_timeout = int(resolved.get("download_timeout_sec", max(timeout, 180)))

    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=run_cwd,
            env=sub_env,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ApiError(f"CLI '{raw_binary}' timed out after {timeout}s") from exc
    except OSError as exc:
        raise ApiError(f"Failed to execute CLI '{raw_binary}': {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:800]
        raise ApiError(
            f"CLI '{raw_binary}' exited with code {proc.returncode}: {detail}",
            status_code=proc.returncode,
        )

    candidates: list[str] = []
    stdout_json = _parse_json_stdout(proc.stdout or "")
    if cli_cfg.get("output_json_path") and stdout_json is not None:
        candidates.extend(_normalize_extracted(extract_path(stdout_json, str(cli_cfg["output_json_path"]))))

    if not candidates and cli_cfg.get("output_regex"):
        pattern = re.compile(str(cli_cfg["output_regex"]))
        for match in pattern.finditer(proc.stdout or ""):
            val = match.group(1) if match.lastindex else match.group(0)
            if val and val.strip():
                candidates.append(val.strip())

    # Filesystem fallback: explicit out_file or newly created/updated media files in out_dir
    if not candidates:
        if out_file.is_file() and out_file.stat().st_size > 0:
            if out_file_before_mtime is None or out_file.stat().st_mtime != out_file_before_mtime:
                candidates.append(str(out_file))
    if not candidates:
        after_snap = _snapshot_dir(out_dir)
        created_or_updated = [
            str(p)
            for p, mtime in sorted(after_snap.items(), key=lambda kv: kv[1])
            if p not in before_snap or before_snap[p] != mtime
        ]
        candidates.extend(created_or_updated)

    download_urls = bool(cli_cfg.get("download_urls", True))
    saved: list[str] = []
    for idx, item in enumerate(dict.fromkeys(candidates), start=1):
        if item.startswith("data:"):
            saved.append(
                str(save_base64_data(item, out_target, prefix=context["provider_id"], index=idx, default_ext=default_ext))
            )
        elif item.startswith(("http://", "https://")):
            if download_urls:
                saved.append(
                    str(
                        download_file(
                            item,
                            out_target,
                            prefix=context["provider_id"],
                            index=idx,
                            default_ext=default_ext,
                            timeout=download_timeout,
                        )
                    )
                )
            else:
                saved.append(item)
        else:
            p = Path(item).expanduser()
            if p.is_file():
                saved.append(str(p))

    if not saved:
        snippet = (proc.stdout or "").strip()[:300]
        raise ApiError(f"CLI '{raw_binary}' succeeded but no output file or URL was found. stdout: {snippet}")

    task_id = None
    if cli_cfg.get("task_id_json_path") and stdout_json is not None:
        tid = extract_path(stdout_json, str(cli_cfg["task_id_json_path"]))
        if tid:
            task_id = str(tid)

    return {
        "status": "completed",
        "outputs": saved,
        "task_id": task_id,
        "model": model,
        "raw": stdout_json if stdout_json is not None else {"stdout": proc.stdout},
    }
