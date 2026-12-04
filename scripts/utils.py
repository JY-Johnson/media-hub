"""Shared utilities for Media Hub configuration, HTTP calls, templates, and media I/O."""

from __future__ import annotations

import base64
import datetime as dt
import http.client
import json
import mimetypes
import os
import re
import shutil
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - surfaced with actionable message on config load
    yaml = None  # type: ignore[assignment]

ENV_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
DEFAULT_USER_AGENT = "media-hub/1.0"
SENSITIVE_HEADER_TOKENS = ("auth", "key", "token", "secret", "cookie")
DEFAULT_ASPECT_RATIO_SIZES: dict[str, str] = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "21:9": "1536x1024",
    "2.35:1": "1536x1024",
}


class ApiError(RuntimeError):
    """Structured error raised on HTTP, network, or provider configuration failures."""

    def __init__(self, message: str, status_code: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def deep_merge_dicts(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge two dicts without mutating either input."""
    merged: dict[str, Any] = dict(base)
    for key, val in override.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = deep_merge_dicts(merged[key], val)
        else:
            merged[key] = val
    return merged


def parse_dotenv(path: Path) -> dict[str, str]:
    """Parse a simple .env file into key-value pairs."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def load_env_layers(skill_dir: Path, cwd: Path) -> dict[str, str]:
    """Load layered .env files merged beneath active process environment variables."""
    merged: dict[str, str] = {}
    candidates = [
        Path.home() / ".media-hub" / ".env",
        skill_dir / ".env",
        cwd / ".media-hub" / ".env",
    ]
    for env_file in candidates:
        merged.update(parse_dotenv(env_file))
    # Explicit process environment variables always take highest priority.
    merged.update(os.environ)
    return merged


def find_env_placeholders(obj: Any) -> list[str]:
    """Collect all ${ENV_VAR} names referenced inside a nested config structure."""
    found: list[str] = []
    if isinstance(obj, str):
        found.extend(ENV_PLACEHOLDER_RE.findall(obj))
    elif isinstance(obj, dict):
        for value in obj.values():
            found.extend(find_env_placeholders(value))
    elif isinstance(obj, list):
        for item in obj:
            found.extend(find_env_placeholders(item))
    return sorted(set(found))


def resolve_env_placeholders(obj: Any, env: dict[str, str]) -> Any:
    """Substitute ${ENV_VAR} placeholders using values from env."""
    if isinstance(obj, str):
        return ENV_PLACEHOLDER_RE.sub(lambda m: env.get(m.group(1), ""), obj)
    if isinstance(obj, dict):
        return {k: resolve_env_placeholders(v, env) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_env_placeholders(item, env) for item in obj]
    return obj


def _load_yaml_file(path: Path) -> dict[str, Any]:
    if yaml is None:
        raise ApiError("PyYAML is required to load providers.yaml. Install it with: pip install pyyaml")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ApiError(f"Expected YAML mapping in {path}")
    return data


def load_providers_config(skill_dir: Path, cwd: Path) -> dict[str, Any]:
    """Load and deep-merge skill, user (~/.media-hub), and workspace providers.yaml."""
    base_path = skill_dir / "providers.yaml"
    config: dict[str, Any] = {"defaults": {}, "providers": {}}
    if base_path.is_file():
        config = deep_merge_dicts(config, _load_yaml_file(base_path))

    seen_paths = {base_path.resolve()} if base_path.is_file() else set()
    layer_paths = [
        Path.home() / ".media-hub" / "providers.yaml",
        cwd / ".media-hub" / "providers.yaml",
    ]
    for layer_path in layer_paths:
        if not layer_path.is_file():
            continue
        resolved_path = layer_path.resolve()
        if resolved_path in seen_paths:
            continue
        seen_paths.add(resolved_path)
        override = _load_yaml_file(layer_path)
        if isinstance(override.get("defaults"), dict):
            config["defaults"] = deep_merge_dicts(config.get("defaults") or {}, override["defaults"])
        for pid, pcfg in (override.get("providers") or {}).items():
            if pid in config["providers"] and isinstance(config["providers"][pid], dict) and isinstance(pcfg, dict):
                config["providers"][pid] = deep_merge_dicts(config["providers"][pid], pcfg)
            else:
                config["providers"][pid] = pcfg
    config.setdefault("defaults", {})
    config.setdefault("providers", {})
    return config


def check_provider_readiness(provider_cfg: dict[str, Any], env: dict[str, str]) -> tuple[bool, list[str]]:
    """Return (is_ready, missing_requirements) without revealing secret values."""
    if not provider_cfg.get("enabled", True):
        return False, []
    required = find_env_placeholders(provider_cfg)
    key_env = (provider_cfg.get("auth") or {}).get("key_env")
    if key_env and key_env not in required:
        required.append(key_env)
    missing = [name for name in sorted(set(required)) if not env.get(name, "").strip()]

    if provider_cfg.get("protocol") == "cli_bridge":
        cli_cfg = provider_cfg.get("cli") or {}
        raw_bin = str(resolve_env_placeholders(cli_cfg.get("binary", ""), env)).strip()
        if not raw_bin:
            missing.append("cli:<binary>")
        else:
            bin_path = Path(raw_bin).expanduser()
            found = bin_path.is_file() or (shutil.which(raw_bin) is not None)
            if not found:
                missing.append(f"cli:{raw_bin}")

    return len(missing) == 0, missing


def build_auth_headers(
    provider_cfg: dict[str, Any],
    env: dict[str, str],
    extra_headers: dict[str, Any] | None = None,
    template_vars: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Build authentication and static/dynamic headers for a provider and endpoint."""
    headers: dict[str, str] = {}
    auth = provider_cfg.get("auth") or {}
    key_env = auth.get("key_env")
    if key_env:
        token = env.get(key_env, "").strip()
        if not token:
            raise ApiError(f"Missing required API key environment variable: {key_env}")
        header_name = auth.get("header", "Authorization")
        prefix = auth.get("prefix", "Bearer ")
        headers[header_name] = f"{prefix}{token}"

    for header_map in (provider_cfg.get("extra_headers") or {}, extra_headers or {}):
        for k, v in header_map.items():
            val = resolve_env_placeholders(v, env)
            if template_vars:
                val = render_template(val, template_vars)
            if val is not None and str(val) != "":
                headers[str(k)] = str(val)
    return headers


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    """Mask sensitive header values for safe dry-run or diagnostic display."""
    redacted: dict[str, str] = {}
    for k, v in headers.items():
        lower_k = k.lower()
        if any(tok in lower_k for tok in SENSITIVE_HEADER_TOKENS):
            if "<MISSING:" in v:
                redacted[k] = v
            elif " " in v:
                scheme, secret = v.split(" ", 1)
                preview = f"{secret[:3]}***" if len(secret) > 6 else "***"
                redacted[k] = f"{scheme} {preview}"
            else:
                redacted[k] = f"{v[:3]}***" if len(v) > 6 else "***"
        else:
            redacted[k] = v
    return redacted


def summarize_payload_for_dry_run(obj: Any) -> Any:
    """Replace huge inline base64 data URIs with compact summaries for dry-run inspection."""
    if isinstance(obj, str):
        if obj.startswith("data:") and ";base64," in obj and len(obj) > 120:
            header, b64 = obj.split(",", 1)
            approx_bytes = (len(b64) * 3) // 4
            return f"<{header},... ({approx_bytes} bytes)>"
        return obj
    if isinstance(obj, dict):
        return {k: summarize_payload_for_dry_run(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [summarize_payload_for_dry_run(item) for item in obj]
    return obj


def _set_nested(target: dict[str, Any], key: str, value: Any) -> None:
    parts = [p.strip() for p in key.split(".") if p.strip()]
    if len(parts) <= 1:
        target[key] = value
        return
    cur = target
    for part in parts[:-1]:
        existing = cur.get(part)
        if not isinstance(existing, dict):
            existing = {}
            cur[part] = existing
        cur = existing
    cur[parts[-1]] = value


def parse_extra_params(pairs: list[str] | None) -> dict[str, Any]:
    """Parse repeatable key=value CLI overrides (supports dot keys, JSON literals, and @path files)."""
    result: dict[str, Any] = {}
    for pair in pairs or []:
        if "=" not in pair:
            raise ApiError(f"Invalid --param '{pair}'. Expected key=value format.")
        key, raw_val = pair.split("=", 1)
        key = key.strip()
        if not key:
            raise ApiError(f"Invalid --param '{pair}': empty key.")
        val_str = raw_val.strip()
        if val_str.startswith("@") and len(val_str) > 1:
            _set_nested(result, key, resolve_media_input(val_str[1:], mode="base64_data_url"))
            continue
        try:
            parsed = json.loads(val_str)
            _set_nested(result, key, parsed)
        except json.JSONDecodeError:
            _set_nested(result, key, raw_val)
    return result


def join_url(base_url: str, path: str) -> str:
    """Safely join a base URL and relative or absolute endpoint path."""
    if path.startswith(("http://", "https://")):
        return path
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def encode_multipart(
    fields: dict[str, Any],
    files: dict[str, Path] | list[tuple[str, Path]],
) -> tuple[bytes, str]:
    """Encode form fields and files as multipart/form-data."""
    boundary = f"----MediaHubBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for name, value in fields.items():
        if value is None:
            continue
        values = value if isinstance(value, list) else [value]
        for item in values:
            if item is None:
                continue
            text_val = json.dumps(item, ensure_ascii=False) if isinstance(item, (dict, list)) else str(item)
            chunks.append(f"--{boundary}\r\n".encode("utf-8"))
            chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            chunks.append(f"{text_val}\r\n".encode("utf-8"))

    file_items: list[tuple[str, Path]] = list(files.items()) if isinstance(files, dict) else list(files)
    for field_name, file_path in file_items:
        mime = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        chunks.append(f"--{boundary}\r\n".encode("utf-8"))
        chunks.append(
            f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'.encode("utf-8")
        )
        chunks.append(f"Content-Type: {mime}\r\n\r\n".encode("utf-8"))
        chunks.append(file_path.read_bytes())
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _parse_retry_after(headers: Any, default_delay: float) -> float:
    if not headers:
        return default_delay
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return default_delay
    try:
        return max(0.1, min(30.0, float(str(raw).strip())))
    except ValueError:
        return default_delay


def http_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    multipart_fields: dict[str, Any] | None = None,
    multipart_files: dict[str, Path] | list[tuple[str, Path]] | None = None,
    timeout: int = 120,
    max_retries: int = 2,
    retry_statuses: tuple[int, ...] = (429,),
    retry_network: bool = False,
) -> tuple[int, bytes, dict[str, str]]:
    """Perform an HTTP request using Python stdlib with safe, configurable retries.

    By default only HTTP 429 is retried so POST submit calls are never accidentally
    duplicated on 5xx/timeout errors. Callers doing idempotent GET polling or downloads
    can opt into retrying 5xx and transient network errors.
    """
    req_headers = dict(headers or {})
    if not any(k.lower() == "user-agent" for k in req_headers):
        req_headers["User-Agent"] = DEFAULT_USER_AGENT
    data: bytes | None = None

    if multipart_fields is not None or multipart_files is not None:
        data, content_type = encode_multipart(multipart_fields or {}, multipart_files or {})
        req_headers["Content-Type"] = content_type
    elif json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")

    attempt = 0
    while True:
        req = urllib.request.Request(url=url, data=data, headers=req_headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, resp.read(), resp_headers
        except urllib.error.HTTPError as exc:
            err_bytes = exc.read()
            try:
                err_body: Any = json.loads(err_bytes.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                err_body = err_bytes.decode("utf-8", errors="replace")
            if exc.code in retry_statuses and attempt < max_retries:
                delay = _parse_retry_after(exc.headers, min(8.0, 1.0 * (2**attempt)))
                time.sleep(delay)
                attempt += 1
                continue
            raise ApiError(f"HTTP {exc.code} calling {url}: {err_body}", status_code=exc.code, body=err_body) from exc
        except (urllib.error.URLError, TimeoutError, socket.timeout, http.client.HTTPException, OSError) as exc:
            if retry_network and attempt < max_retries:
                time.sleep(min(8.0, 1.0 * (2**attempt)))
                attempt += 1
                continue
            reason = getattr(exc, "reason", None) or str(exc) or exc.__class__.__name__
            raise ApiError(f"Network error calling {url}: {reason}") from exc


def http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    multipart_fields: dict[str, Any] | None = None,
    multipart_files: dict[str, Path] | list[tuple[str, Path]] | None = None,
    timeout: int = 120,
    max_retries: int = 2,
    retry_statuses: tuple[int, ...] = (429,),
    retry_network: bool = False,
) -> Any:
    """Perform an HTTP request and decode a JSON response."""
    req_headers = {"Accept": "application/json", **(headers or {})}
    status, raw_bytes, _ = http_request(
        method=method,
        url=url,
        headers=req_headers,
        json_body=json_body,
        multipart_fields=multipart_fields,
        multipart_files=multipart_files,
        timeout=timeout,
        max_retries=max_retries,
        retry_statuses=retry_statuses,
        retry_network=retry_network,
    )
    text = raw_bytes.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ApiError(f"Non-JSON response (HTTP {status}) from {url}: {text[:300]}", status_code=status, body=text) from exc


def extract_path(data: Any, path: str | None) -> Any:
    """Extract a nested value using dot-delimited keys, list indices, or '*' wildcard."""
    if not path:
        return None

    def _walk(current: Any, segments: list[str]) -> Any:
        if not segments:
            return current
        seg, rest = segments[0], segments[1:]
        if seg == "*" and isinstance(current, list):
            items = []
            for elem in current:
                val = _walk(elem, rest)
                if val is not None:
                    if isinstance(val, list) and rest and "*" in rest:
                        items.extend(val)
                    else:
                        items.append(val)
            return items or None
        if isinstance(current, dict) and seg in current:
            return _walk(current[seg], rest)
        if isinstance(current, list) and seg.isdigit():
            idx = int(seg)
            if idx < len(current):
                return _walk(current[idx], rest)
            return None
        return None

    return _walk(data, path.split("."))


def find_template_vars(obj: Any) -> set[str]:
    """Collect all {{var}} placeholder names referenced in a nested template structure."""
    found: set[str] = set()
    if isinstance(obj, str):
        found.update(TEMPLATE_VAR_RE.findall(obj))
    elif isinstance(obj, dict):
        for val in obj.values():
            found.update(find_template_vars(val))
    elif isinstance(obj, list):
        for item in obj:
            found.update(find_template_vars(item))
    return found


def render_template(obj: Any, variables: dict[str, Any], omit_empty: bool = False) -> Any:
    """Recursively replace {{var}} placeholders; preserve non-string types on exact match."""
    if isinstance(obj, str):
        exact = TEMPLATE_VAR_RE.fullmatch(obj.strip())
        if exact:
            return variables.get(exact.group(1))
        return TEMPLATE_VAR_RE.sub(lambda m: "" if variables.get(m.group(1)) is None else str(variables.get(m.group(1))), obj)
    if isinstance(obj, list):
        rendered_list = [render_template(item, variables, omit_empty=omit_empty) for item in obj]
        return [x for x in rendered_list if not (omit_empty and (x is None or x == "" or x == [] or x == {}))]
    if isinstance(obj, dict):
        rendered_dict: dict[str, Any] = {}
        for k, v in obj.items():
            rv = render_template(v, variables, omit_empty=omit_empty)
            if omit_empty and (rv is None or rv == "" or rv == [] or rv == {}):
                continue
            rendered_dict[k] = rv
        return rendered_dict
    return obj


def file_to_data_url(file_path: Path) -> str:
    """Encode a local media file as a base64 data URL."""
    mime = mimetypes.guess_type(str(file_path))[0] or "image/png"
    b64 = base64.b64encode(file_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def resolve_media_input(value: str | None, mode: str = "base64_data_url") -> str | None:
    """Resolve a URL or local file path according to the provider's image_input_mode."""
    if not value:
        return None
    if value.startswith(("http://", "https://", "data:")):
        return value
    path = Path(value).expanduser()
    if not path.is_file():
        raise ApiError(f"Input media file not found: {value}")
    if mode == "base64_data_url":
        return file_to_data_url(path)
    if mode == "url":
        raise ApiError(f"Provider requires a public URL for media input, got local file: {value}")
    return str(path.resolve())


def normalize_media_list(value: str | list[str] | None) -> list[str]:
    """Normalize a single media path/URL or list of media paths/URLs into a flat list."""
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [item for item in value if item]


def resolve_media_inputs(values: str | list[str] | None, mode: str = "base64_data_url") -> list[str]:
    """Resolve one or more media inputs according to image_input_mode."""
    resolved: list[str] = []
    for item in normalize_media_list(values):
        val = resolve_media_input(item, mode=mode)
        if val:
            resolved.append(val)
    return resolved


def materialize_local_file(value: str, temp_dir: Path, timeout: int = 120) -> Path:
    """Ensure a local file path, data URI, or HTTP URL exists as a local file for multipart upload."""
    if value.startswith("data:"):
        return save_base64_data(value, temp_dir, prefix="upload", index=1, default_ext=".png")
    if value.startswith(("http://", "https://")):
        return download_file(value, temp_dir, prefix="upload", index=1, default_ext=".png", timeout=timeout)
    path = Path(value).expanduser()
    if not path.is_file():
        raise ApiError(f"Input media file not found: {value}")
    return path


def _is_output_template(out_spec: str | None) -> bool:
    return bool(out_spec and ("{index}" in out_spec or "{ext}" in out_spec or "{provider}" in out_spec))


def ensure_output_dir(base_output_dir: str | Path, custom_out: str | None = None) -> Path:
    """Resolve and create the target output directory (or return template/file target path)."""
    if custom_out:
        out_path = Path(custom_out).expanduser()
        if _is_output_template(custom_out) or out_path.suffix:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            return out_path
        out_path.mkdir(parents=True, exist_ok=True)
        return out_path
    day_dir = Path(base_output_dir).expanduser() / dt.datetime.now().strftime("%Y%m%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    return day_dir


def _build_target_file(out_target: Path, prefix: str, index: int, ext: str) -> Path:
    out_str = str(out_target)
    if _is_output_template(out_str):
        ext_no_dot = ext.lstrip(".")
        rendered = (
            out_str.replace("{provider}", prefix)
            .replace("{index}", f"{index:02d}")
            .replace(".{ext}", f".{ext_no_dot}")
            .replace("{ext}", ext)
        )
        target = Path(rendered)
        target.parent.mkdir(parents=True, exist_ok=True)
        return target
    if out_target.suffix:
        if index == 1:
            return out_target
        return out_target.with_name(f"{out_target.stem}_{index}{out_target.suffix}")
    stamp = dt.datetime.now().strftime("%H%M%S")
    rand = uuid.uuid4().hex[:6]
    return out_target / f"{prefix}_{stamp}_{rand}_{index:02d}{ext}"


def save_base64_data(
    data_or_uri: str,
    out_target: Path,
    prefix: str = "media",
    index: int = 1,
    default_ext: str = ".png",
) -> Path:
    """Decode base64 data or a data: URI and write it to disk."""
    ext = default_ext
    payload = data_or_uri
    if data_or_uri.startswith("data:") and "," in data_or_uri:
        header, payload = data_or_uri.split(",", 1)
        mime = header.split(";")[0].removeprefix("data:")
        guessed = mimetypes.guess_extension(mime)
        if guessed:
            ext = ".jpg" if guessed == ".jpe" else guessed
    target = _build_target_file(out_target, prefix, index, ext)
    target.write_bytes(base64.b64decode(payload))
    return target


def _safe_ext_from_url(url: str) -> str:
    parsed_path = urllib.parse.urlparse(url).path
    ext = Path(parsed_path).suffix.lower()
    if ext and 2 <= len(ext) <= 6 and ext[1:].isalnum():
        return ".jpg" if ext == ".jpe" else ext
    return ""


def download_file(
    url: str,
    out_target: Path,
    prefix: str = "media",
    index: int = 1,
    default_ext: str = ".png",
    headers: dict[str, str] | None = None,
    timeout: int = 120,
) -> Path:
    """Download a remote media URL to disk with transient retry support."""
    if url.startswith("data:"):
        return save_base64_data(url, out_target, prefix=prefix, index=index, default_ext=default_ext)
    _, raw_bytes, resp_headers = http_request(
        "GET",
        url,
        headers=headers,
        timeout=timeout,
        max_retries=2,
        retry_statuses=(429, 500, 502, 503, 504),
        retry_network=True,
    )
    content_type = resp_headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type.startswith("text/html"):
        raise ApiError(f"Expected media content from {url}, got HTML response (content-type: {content_type})")
    ext = _safe_ext_from_url(url)
    if not ext:
        ext = mimetypes.guess_extension(content_type) or default_ext
        if ext == ".jpe":
            ext = ".jpg"
    target = _build_target_file(out_target, prefix, index, ext)
    target.write_bytes(raw_bytes)
    return target


def load_prompt_text(prompt: str | None, prompt_files: str | list[str] | None = None) -> str:
    """Assemble final prompt text from one or more prompt files and/or inline --prompt."""
    chunks: list[str] = []
    files: list[str]
    if not prompt_files:
        files = []
    elif isinstance(prompt_files, str):
        files = [prompt_files]
    else:
        files = [f for f in prompt_files if f]

    for file_spec in files:
        path = Path(file_spec).expanduser()
        if not path.is_file():
            raise ApiError(f"Prompt file not found: {file_spec}")
        text = path.read_text(encoding="utf-8").strip()
        if text:
            chunks.append(text)

    if prompt and prompt.strip():
        chunks.append(prompt.strip())

    combined = "\n\n".join(chunks).strip()
    if not combined:
        raise ApiError("Prompt is required. Pass --prompt and/or --prompt-file.")
    return combined


def resolve_size_from_aspect_ratio(
    explicit_size: str | None,
    explicit_aspect_ratio: str | None,
    provider_cfg: dict[str, Any],
) -> str | None:
    """Resolve pixel size from explicit size, aspect ratio mapping, or provider defaults."""
    if explicit_size:
        return explicit_size

    defaults = provider_cfg.get("defaults") or {}
    ratio_map = dict(DEFAULT_ASPECT_RATIO_SIZES)
    custom_map = provider_cfg.get("aspect_ratio_sizes") or {}
    if isinstance(custom_map, dict):
        for k, v in custom_map.items():
            if v:
                ratio_map[str(k).strip()] = str(v).strip()

    if explicit_aspect_ratio:
        mapped = ratio_map.get(str(explicit_aspect_ratio).strip())
        if mapped:
            return mapped

    if defaults.get("size"):
        return str(defaults["size"])

    default_ar = defaults.get("aspect_ratio")
    if default_ar:
        return ratio_map.get(str(default_ar).strip())
    return None


def load_manifest_file(path: str | Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load a JSON or YAML batch manifest into (defaults, jobs)."""
    manifest_path = Path(path).expanduser()
    if not manifest_path.is_file():
        raise ApiError(f"Batch manifest not found: {path}")
    text = manifest_path.read_text(encoding="utf-8")
    if manifest_path.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ApiError(f"Invalid JSON in batch manifest {path}: {exc}") from exc
    else:
        if yaml is None:
            raise ApiError("PyYAML is required to load YAML manifests. Install it with: pip install pyyaml")
        data = yaml.safe_load(text)

    if isinstance(data, list):
        jobs = data
        defaults: dict[str, Any] = {}
    elif isinstance(data, dict) and isinstance(data.get("jobs"), list):
        defaults = dict(data.get("defaults") or {})
        jobs = data["jobs"]
    else:
        raise ApiError(f"Batch manifest {path} must be a list of jobs or a mapping with a 'jobs' list.")

    if not jobs:
        raise ApiError(f"Batch manifest {path} contains no jobs.")
    for idx, job in enumerate(jobs):
        if not isinstance(job, dict):
            raise ApiError(f"Job #{idx + 1} in {path} must be a mapping/object.")
    return defaults, jobs


def append_history(history_path: str | Path, record: dict[str, Any]) -> None:
    """Append an async task event as JSONL for safe resumption."""
    path = Path(history_path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def read_history(
    history_path: str | Path,
    limit: int = 20,
    provider: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """Read and consolidate JSONL task history by task_id, newest first."""
    path = Path(history_path).expanduser()
    if not path.is_file():
        return []
    merged_by_id: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        tid = str(rec.get("task_id") or "")
        if not tid:
            continue
        if tid in merged_by_id:
            merged_by_id[tid].update({k: v for k, v in rec.items() if v is not None})
            order.remove(tid)
            order.append(tid)
        else:
            merged_by_id[tid] = dict(rec)
            order.append(tid)

    records = [merged_by_id[tid] for tid in reversed(order)]
    if provider:
        records = [r for r in records if r.get("provider") == provider]
    if task_id:
        records = [r for r in records if str(r.get("task_id")) == str(task_id)]
    return records[: max(1, limit)]
