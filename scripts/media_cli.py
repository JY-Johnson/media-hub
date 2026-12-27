"""Unified CLI entrypoint for Media Hub."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import sys
import time
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from adapters import get_adapter
from utils import (
    ApiError,
    check_provider_readiness,
    deep_merge_dicts,
    load_env_layers,
    load_manifest_file,
    load_prompt_text,
    load_providers_config,
    normalize_media_list,
    parse_extra_params,
    read_history,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_RUNNING = 2


def _parse_number(raw: str) -> int | float:
    try:
        return int(raw)
    except ValueError:
        try:
            return float(raw)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"Invalid number: {raw}") from exc


def _emit(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload, ensure_ascii=False))


def _load_runtime(cwd: Path) -> tuple[dict[str, Any], dict[str, str]]:
    env = load_env_layers(SKILL_DIR, cwd)
    cfg = load_providers_config(SKILL_DIR, cwd)
    return cfg, env


def _build_context(provider_id: str, cfg: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    defaults = cfg.get("defaults") or {}
    return {
        "provider_id": provider_id,
        "env": env,
        "output_dir": defaults.get("output_dir", "./outputs/media-hub"),
        "history_file": defaults.get("history_file", "~/.media-hub/history.jsonl"),
        "timeout_sec": defaults.get("timeout_sec", 120),
    }


def _get_provider(cfg: dict[str, Any], provider_id: str) -> dict[str, Any]:
    providers = cfg.get("providers") or {}
    if provider_id not in providers:
        raise ApiError(f"Unknown provider '{provider_id}'. Run 'list' to see configured providers.")
    pcfg = providers[provider_id]
    if not pcfg.get("enabled", True):
        raise ApiError(f"Provider '{provider_id}' is disabled in providers.yaml.")
    return pcfg


def _infer_task_type_and_cap(args: argparse.Namespace) -> tuple[str, str]:
    if getattr(args, "type", None):
        target_type = args.type
    elif any(getattr(args, attr, None) is not None for attr in ("first_frame", "last_frame", "duration", "resolution")):
        target_type = "video"
    else:
        target_type = "image"

    has_image = bool(getattr(args, "image", None))
    has_frame = bool(getattr(args, "first_frame", None) or getattr(args, "last_frame", None))
    if target_type == "video":
        cap = "i2v" if (has_frame or has_image) else "t2v"
    else:
        cap = "i2i" if has_image else "t2i"
    return target_type, cap


def _resolve_provider(
    cfg: dict[str, Any],
    env: dict[str, str],
    args: argparse.Namespace,
) -> tuple[str, dict[str, Any], bool]:
    provider_arg = getattr(args, "provider", None)
    if provider_arg and provider_arg != "auto":
        return provider_arg, _get_provider(cfg, provider_arg), False

    target_type, required_cap = _infer_task_type_and_cap(args)
    providers = cfg.get("providers") or {}
    defaults = cfg.get("defaults") or {}

    def _matches(pcfg: dict[str, Any]) -> bool:
        if not pcfg.get("enabled", True):
            return False
        ready, _ = check_provider_readiness(pcfg, env)
        if not ready:
            return False
        if pcfg.get("type") != target_type:
            return False
        caps = pcfg.get("capabilities") or []
        return (not caps) or (required_cap in caps)

    default_pid = defaults.get(f"default_{target_type}_provider")
    if default_pid and default_pid in providers and _matches(providers[default_pid]):
        return default_pid, providers[default_pid], True

    candidates: list[tuple[int, int, str, dict[str, Any]]] = []
    for idx, (pid, pcfg) in enumerate(providers.items()):
        if _matches(pcfg):
            priority = int(pcfg.get("priority", 0))
            candidates.append((-priority, idx, pid, pcfg))

    if not candidates:
        raise ApiError(
            f"No ready provider found for type='{target_type}', capability='{required_cap}'. "
            "Run 'doctor --json' to inspect missing environment variables."
        )
    candidates.sort(key=lambda x: (x[0], x[1]))
    _, _, chosen_id, chosen_cfg = candidates[0]
    return chosen_id, chosen_cfg, True


def _existing_paths(paths: list[Path]) -> list[str]:
    return [str(p) for p in paths if p.is_file()]


def cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, env = _load_runtime(cwd)
    defaults = cfg.get("defaults") or {}
    history_file = str(Path(defaults.get("history_file", "~/.media-hub/history.jsonl")).expanduser())
    providers_report: list[dict[str, Any]] = []
    for pid, pcfg in (cfg.get("providers") or {}).items():
        ready, missing = check_provider_readiness(pcfg, env)
        providers_report.append(
            {
                "id": pid,
                "enabled": bool(pcfg.get("enabled", True)),
                "ready": ready,
                "type": pcfg.get("type"),
                "protocol": pcfg.get("protocol"),
                "model": pcfg.get("model"),
                "missing_env": missing,
            }
        )
    ready_count = sum(1 for item in providers_report if item["ready"])
    payload = {
        "ready_count": ready_count,
        "total": len(providers_report),
        "history_file": history_file,
        "config_files": _existing_paths(
            [
                SKILL_DIR / "providers.yaml",
                Path.home() / ".media-hub" / "providers.yaml",
                cwd / ".media-hub" / "providers.yaml",
            ]
        ),
        "env_files": _existing_paths(
            [
                Path.home() / ".media-hub" / ".env",
                SKILL_DIR / ".env",
                cwd / ".media-hub" / ".env",
            ]
        ),
        "providers": providers_report,
    }
    _emit(payload, args.json)
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    cfg, env = _load_runtime(Path.cwd())
    items: list[dict[str, Any]] = []
    for pid, pcfg in (cfg.get("providers") or {}).items():
        ready, _ = check_provider_readiness(pcfg, env)
        if args.ready and not ready:
            continue
        if args.type and pcfg.get("type") != args.type:
            continue
        caps = pcfg.get("capabilities") or []
        if args.capability and args.capability not in caps:
            continue
        items.append(
            {
                "id": pid,
                "enabled": bool(pcfg.get("enabled", True)),
                "ready": ready,
                "type": pcfg.get("type"),
                "protocol": pcfg.get("protocol"),
                "model": pcfg.get("model"),
                "priority": int(pcfg.get("priority", 0)),
                "capabilities": caps,
                "best_for": pcfg.get("best_for", ""),
                "defaults": pcfg.get("defaults") or {},
            }
        )
    _emit({"providers": items}, args.json)
    return EXIT_OK


def cmd_show(args: argparse.Namespace) -> int:
    cfg, env = _load_runtime(Path.cwd())
    providers = cfg.get("providers") or {}
    if args.provider not in providers:
        raise ApiError(f"Unknown provider '{args.provider}'. Run 'list' to see configured providers.")
    pcfg = providers[args.provider]
    ready, missing = check_provider_readiness(pcfg, env)
    info: dict[str, Any] = {
        "id": args.provider,
        "enabled": bool(pcfg.get("enabled", True)),
        "ready": ready,
        "missing_env": missing,
        "type": pcfg.get("type"),
        "protocol": pcfg.get("protocol"),
        "model": pcfg.get("model"),
        "priority": int(pcfg.get("priority", 0)),
        "capabilities": pcfg.get("capabilities") or [],
        "best_for": pcfg.get("best_for", ""),
        "image_input_mode": pcfg.get("image_input_mode"),
        "defaults": pcfg.get("defaults") or {},
        "endpoints": pcfg.get("endpoints") or {},
        "auth": {
            "header": (pcfg.get("auth") or {}).get("header", "Authorization"),
            "key_env": (pcfg.get("auth") or {}).get("key_env"),
        },
    }
    if pcfg.get("protocol") == "async_rest":
        submit = pcfg.get("submit") or {}
        poll = pcfg.get("poll") or {}
        info["submit"] = {
            "method": submit.get("method", "POST"),
            "path": submit.get("path"),
            "task_id_path": submit.get("task_id_path"),
        }
        info["poll"] = {
            "method": poll.get("method", "GET"),
            "path": poll.get("path"),
            "interval_sec": poll.get("interval_sec", 5),
            "timeout_sec": poll.get("timeout_sec", 600),
            "status_path": poll.get("status_path"),
        }
    elif pcfg.get("protocol") == "cli_bridge":
        cli_cfg = pcfg.get("cli") or {}
        info["cli"] = {
            "binary": cli_cfg.get("binary"),
            "output_json_path": cli_cfg.get("output_json_path"),
            "timeout_sec": cli_cfg.get("timeout_sec"),
        }
    _emit(info, args.json)
    return EXIT_OK


def _execute_generation_spec(
    cfg: dict[str, Any],
    env: dict[str, str],
    spec: dict[str, Any],
) -> dict[str, Any]:
    ns = argparse.Namespace(
        provider=spec.get("provider") or "auto",
        type=spec.get("type"),
        image=spec.get("image"),
        first_frame=spec.get("first_frame"),
        last_frame=spec.get("last_frame"),
        duration=spec.get("duration"),
        resolution=spec.get("resolution"),
    )
    provider_id, pcfg, auto_selected = _resolve_provider(cfg, env, ns)
    ready, missing = check_provider_readiness(pcfg, env)

    dry_run = bool(spec.get("dry_run"))
    effective_env = dict(env)
    if not ready:
        if dry_run:
            for var_name in missing:
                effective_env.setdefault(var_name, f"<MISSING:{var_name}>")
        else:
            raise ApiError(f"Provider '{provider_id}' is not ready. Missing env vars: {', '.join(missing)}")

    prompt_text = load_prompt_text(spec.get("prompt"), spec.get("prompt_files"))
    adapter = get_adapter(pcfg.get("protocol", ""))
    params = {
        "prompt": prompt_text,
        "model": spec.get("model"),
        "image": spec.get("image"),
        "mask": spec.get("mask"),
        "first_frame": spec.get("first_frame"),
        "last_frame": spec.get("last_frame"),
        "size": spec.get("size"),
        "aspect_ratio": spec.get("aspect_ratio"),
        "duration": spec.get("duration"),
        "resolution": spec.get("resolution"),
        "quality": spec.get("quality"),
        "n": spec.get("n"),
        "out": spec.get("out"),
        "no_wait": bool(spec.get("no_wait")),
        "wait_timeout": spec.get("wait_timeout"),
        "dry_run": dry_run,
        "extra_params": spec.get("extra_params") or {},
    }
    started = time.monotonic()
    res = adapter.run(pcfg, params, _build_context(provider_id, cfg, effective_env))
    res.pop("raw", None)
    res["provider"] = provider_id
    if auto_selected:
        res["auto_selected"] = True
    if dry_run and not ready:
        res["ready"] = False
        res["missing_env"] = missing
    res["elapsed_sec"] = round(time.monotonic() - started, 2)
    return res


def cmd_generate(args: argparse.Namespace) -> int:
    cfg, env = _load_runtime(Path.cwd())
    extra_params = parse_extra_params(args.param)
    spec = {
        "provider": args.provider,
        "type": args.type,
        "prompt": args.prompt,
        "prompt_files": args.prompt_file,
        "model": args.model,
        "image": args.image,
        "mask": args.mask,
        "first_frame": args.first_frame,
        "last_frame": args.last_frame,
        "size": args.size,
        "aspect_ratio": args.aspect_ratio,
        "duration": args.duration,
        "resolution": args.resolution,
        "quality": args.quality,
        "n": args.n,
        "out": args.out,
        "no_wait": args.no_wait,
        "wait_timeout": args.wait_timeout,
        "dry_run": args.dry_run,
        "extra_params": extra_params,
    }
    res = _execute_generation_spec(cfg, env, spec)
    _emit(res, args.json)
    return EXIT_RUNNING if res.get("status") == "running" else EXIT_OK


def _resolve_manifest_file_ref(ref: str, manifest_dir: Path) -> str:
    p = Path(ref).expanduser()
    if p.is_file():
        return str(p)
    alt = manifest_dir / ref
    if alt.is_file():
        return str(alt)
    return ref


def cmd_batch(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, env = _load_runtime(cwd)
    manifest_path = Path(args.manifest).expanduser()
    manifest_defaults, jobs = load_manifest_file(manifest_path)
    manifest_dir = manifest_path.resolve().parent

    concurrency = max(1, int(args.concurrency or manifest_defaults.get("concurrency") or 3))
    delay = 0.0 if args.dry_run else max(0.0, float(args.delay if args.delay is not None else manifest_defaults.get("delay", 0.2)))
    cli_provider = args.provider if (args.provider and args.provider != "auto") else None
    default_out_dir = args.out_dir or manifest_defaults.get("out_dir")

    prepared: list[tuple[int, str, dict[str, Any]]] = []
    for idx, raw_job in enumerate(jobs):
        job_id = str(raw_job.get("id") or f"job-{idx + 1:02d}")
        merged = deep_merge_dicts(manifest_defaults, raw_job)

        # Resolve prompt_file / prompt_files (default + job files concatenated in order)
        default_pfiles = normalize_media_list(manifest_defaults.get("prompt_files") or manifest_defaults.get("prompt_file"))
        job_pfiles = normalize_media_list(raw_job.get("prompt_files") or raw_job.get("prompt_file"))
        combined_pfiles = [
            _resolve_manifest_file_ref(f, manifest_dir)
            for f in (default_pfiles + [f for f in job_pfiles if f not in default_pfiles])
        ]

        out_val = raw_job.get("out")
        if not out_val and default_out_dir:
            out_val = str(Path(default_out_dir).expanduser())

        extra_params = dict(manifest_defaults.get("params") or {})
        if isinstance(raw_job.get("params"), dict):
            extra_params = deep_merge_dicts(extra_params, raw_job["params"])

        provider_val = raw_job.get("provider") or cli_provider or manifest_defaults.get("provider") or "auto"
        spec = {
            "provider": provider_val,
            "type": merged.get("type"),
            "prompt": merged.get("prompt"),
            "prompt_files": combined_pfiles or None,
            "model": merged.get("model"),
            "image": normalize_media_list(merged.get("image")) or None,
            "mask": merged.get("mask"),
            "first_frame": merged.get("first_frame"),
            "last_frame": merged.get("last_frame"),
            "size": merged.get("size"),
            "aspect_ratio": merged.get("aspect_ratio") or merged.get("ar"),
            "duration": merged.get("duration"),
            "resolution": merged.get("resolution"),
            "quality": merged.get("quality"),
            "n": merged.get("n"),
            "out": out_val,
            "no_wait": bool(args.no_wait or merged.get("no_wait")),
            "wait_timeout": args.wait_timeout if args.wait_timeout is not None else merged.get("wait_timeout"),
            "dry_run": bool(args.dry_run or merged.get("dry_run")),
            "extra_params": extra_params,
        }
        prepared.append((idx, job_id, spec))

    started = time.monotonic()
    results: list[dict[str, Any] | None] = [None] * len(prepared)

    def _run_one(item: tuple[int, str, dict[str, Any]]) -> tuple[int, dict[str, Any]]:
        index, jid, spec = item
        if delay > 0 and index > 0:
            time.sleep(min(delay * min(index, concurrency), 5.0))
        try:
            res = _execute_generation_spec(cfg, env, spec)
            res["id"] = jid
            return index, res
        except ApiError as exc:
            return index, {"id": jid, "status": "error", "message": str(exc), "status_code": exc.status_code}
        except Exception as exc:  # pragma: no cover - defensive isolation in worker threads
            return index, {"id": jid, "status": "error", "message": str(exc), "status_code": None}

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(_run_one, item) for item in prepared]
        for fut in as_completed(futures):
            idx, job_res = fut.result()
            results[idx] = job_res

    final_results = [r for r in results if r is not None]
    succeeded = sum(1 for r in final_results if r.get("status") in ("completed", "submitted", "dry_run"))
    running = sum(1 for r in final_results if r.get("status") == "running")
    failed = sum(1 for r in final_results if r.get("status") == "error")

    if args.dry_run and failed == 0:
        overall = "dry_run"
    elif failed == 0 and running == 0:
        overall = "completed"
    elif failed == 0 and running > 0:
        overall = "running"
    elif succeeded > 0 or running > 0:
        overall = "partial"
    else:
        overall = "failed"

    payload = {
        "status": overall,
        "total": len(final_results),
        "succeeded": succeeded,
        "running": running,
        "failed": failed,
        "concurrency": concurrency,
        "elapsed_sec": round(time.monotonic() - started, 2),
        "results": final_results,
    }
    _emit(payload, args.json)
    if failed > 0:
        return EXIT_ERROR
    if running > 0:
        return EXIT_RUNNING
    return EXIT_OK


def _resolve_provider_for_task(cfg: dict[str, Any], provider_arg: str | None, task_id: str) -> str:
    if provider_arg:
        return provider_arg
    defaults = cfg.get("defaults") or {}
    history_file = defaults.get("history_file", "~/.media-hub/history.jsonl")
    matches = read_history(history_file, limit=2, task_id=task_id)
    if len(matches) > 1:
        raise ApiError(
            f"Task '{task_id}' is ambiguous in history. Pass --provider explicitly."
        )
    if matches and matches[0].get("provider"):
        return str(matches[0]["provider"])
    raise ApiError(
        f"Could not infer provider for task '{task_id}' from history. Pass --provider explicitly."
    )


def cmd_init(args: argparse.Namespace) -> int:
    target_dir = (Path.cwd() / ".media-hub") if args.scope == "project" else (Path.home() / ".media-hub")
    target_dir.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    skipped: list[str] = []

    env_dst = target_dir / ".env"
    if env_dst.exists():
        skipped.append(str(env_dst))
    else:
        env_src = SKILL_DIR / ".env.example"
        content = env_src.read_text(encoding="utf-8") if env_src.is_file() else "# Media Hub API secrets\n"
        env_dst.write_text(content, encoding="utf-8")
        created.append(str(env_dst))

    providers_dst = target_dir / "providers.yaml"
    if providers_dst.exists():
        skipped.append(str(providers_dst))
    else:
        starter = (
            "# Custom Media Hub providers (deep-merged over skill defaults)\n"
            "# Copy ready-to-use templates from references/provider-templates.yaml\n"
            "defaults:\n"
            "  # default_image_provider: openai_gpt_image\n"
            "  # default_video_provider: fal_video_async\n"
            "providers: {}\n"
        )
        providers_dst.write_text(starter, encoding="utf-8")
        created.append(str(providers_dst))

    _emit(
        {
            "status": "ok",
            "scope": args.scope,
            "directory": str(target_dir),
            "created": created,
            "skipped": skipped,
        },
        args.json,
    )
    return EXIT_OK


def cmd_status(args: argparse.Namespace) -> int:
    cfg, env = _load_runtime(Path.cwd())
    provider_id = _resolve_provider_for_task(cfg, args.provider, args.task_id)
    pcfg = _get_provider(cfg, provider_id)
    ready, missing = check_provider_readiness(pcfg, env)
    if not ready:
        raise ApiError(f"Provider '{provider_id}' is not ready. Missing env vars: {', '.join(missing)}")
    adapter = get_adapter(pcfg.get("protocol", ""))
    if not hasattr(adapter, "check_status"):
        raise ApiError(
            f"Provider '{provider_id}' uses protocol '{pcfg.get('protocol')}' which does not support task status."
        )
    ctx = _build_context(provider_id, cfg, env)
    if args.model and pcfg.get("protocol") == "async_rest":
        res = adapter.check_status(pcfg, args.task_id, ctx, model_override=args.model)
    else:
        res = adapter.check_status(pcfg, args.task_id, ctx)
    res.pop("raw", None)
    res["provider"] = provider_id
    res["task_id"] = args.task_id
    _emit(res, args.json)
    return EXIT_OK


def cmd_wait(args: argparse.Namespace) -> int:
    cfg, env = _load_runtime(Path.cwd())
    provider_id = _resolve_provider_for_task(cfg, args.provider, args.task_id)
    pcfg = _get_provider(cfg, provider_id)
    ready, missing = check_provider_readiness(pcfg, env)
    if not ready:
        raise ApiError(f"Provider '{provider_id}' is not ready. Missing env vars: {', '.join(missing)}")
    adapter = get_adapter(pcfg.get("protocol", ""))
    if not hasattr(adapter, "wait_for_task"):
        raise ApiError(
            f"Provider '{provider_id}' uses protocol '{pcfg.get('protocol')}' which cannot be waited on."
        )
    params = {"out": args.out, "wait_timeout": args.wait_timeout, "model": args.model}
    res = adapter.wait_for_task(pcfg, args.task_id, params, _build_context(provider_id, cfg, env))
    res.pop("raw", None)
    res["provider"] = provider_id
    _emit(res, args.json)
    return EXIT_RUNNING if res.get("status") == "running" else EXIT_OK


def cmd_history(args: argparse.Namespace) -> int:
    cfg, _ = _load_runtime(Path.cwd())
    defaults = cfg.get("defaults") or {}
    history_file = defaults.get("history_file", "~/.media-hub/history.jsonl")
    records = read_history(
        history_file,
        limit=args.limit,
        provider=args.provider,
        task_id=args.task_id,
    )
    _emit({"history_file": str(Path(history_file).expanduser()), "tasks": records}, args.json)
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="media_cli", description="Unified multi-provider image & video CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize .env and providers.yaml without overwriting existing files")
    p_init.add_argument("--scope", choices=["user", "project"], default="user", help="Target config scope (default: user)")
    p_init.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_init.set_defaults(func=cmd_init)

    p_doc = sub.add_parser("doctor", help="Check provider configuration and missing env vars")
    p_doc.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_doc.set_defaults(func=cmd_doctor)

    p_list = sub.add_parser("list", help="List configured providers")
    p_list.add_argument("--ready", action="store_true", help="Only show providers with required env vars set")
    p_list.add_argument("--type", choices=["image", "video"], help="Filter by media type")
    p_list.add_argument("--capability", help="Filter by capability (e.g. t2i, i2i, t2v, i2v)")
    p_list.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", aliases=["inspect"], help="Inspect a provider's configuration without secrets")
    p_show.add_argument("--provider", required=True, help="Provider ID from providers.yaml")
    p_show.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_show.set_defaults(func=cmd_show)

    p_gen = sub.add_parser("generate", help="Generate or edit an image or video")
    p_gen.add_argument("--provider", default="auto", help="Provider ID from providers.yaml (or 'auto')")
    p_gen.add_argument("--type", choices=["image", "video"], help="Task type hint when --provider is omitted/auto")
    p_gen.add_argument("--prompt", help="Generation prompt (optional if --prompt-file is given)")
    p_gen.add_argument(
        "--prompt-file",
        action="append",
        help="Read prompt text from a .md/.txt file (repeatable; joined before --prompt)",
    )
    p_gen.add_argument("--model", help="Override default model")
    p_gen.add_argument("--image", action="append", help="Reference/edit image path or URL (repeatable)")
    p_gen.add_argument("--mask", help="Optional mask image path or URL for inpainting")
    p_gen.add_argument("--first-frame", help="First frame image path or URL (video)")
    p_gen.add_argument("--last-frame", help="Last frame image path or URL (video)")
    p_gen.add_argument("--size", help="Image size, e.g. 1024x1024")
    p_gen.add_argument("--aspect-ratio", "--ar", dest="aspect_ratio", help="Aspect ratio, e.g. 16:9 (auto-maps to size when supported)")
    p_gen.add_argument("--duration", type=_parse_number, help="Video duration in seconds")
    p_gen.add_argument("--resolution", help="Resolution, e.g. 720p")
    p_gen.add_argument("--quality", help="Quality level, e.g. low, medium, high, hd")
    p_gen.add_argument("--n", type=int, help="Number of outputs")
    p_gen.add_argument("-P", "--param", action="append", help="Extra key=value body parameter (repeatable; supports dot keys, JSON, and @path)")
    p_gen.add_argument("--out", help="Output directory, file path, or template (e.g. ./out/{index}{ext})")
    p_gen.add_argument("--no-wait", action="store_true", help="Return immediately after async submission")
    p_gen.add_argument("--wait-timeout", type=float, help="Max wait seconds for async tasks")
    p_gen.add_argument("--dry-run", action="store_true", help="Preview resolved request without calling the API")
    p_gen.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_gen.set_defaults(func=cmd_generate)

    p_batch = sub.add_parser("batch", help="Run multiple generation jobs concurrently from a JSON/YAML manifest")
    p_batch.add_argument("--manifest", required=True, help="Path to a JSON or YAML batch manifest")
    p_batch.add_argument("--provider", default="auto", help="Default provider ID override for jobs without provider")
    p_batch.add_argument("--concurrency", type=int, help="Max concurrent workers (default: manifest or 3)")
    p_batch.add_argument("--delay", type=float, help="Stagger seconds between initial worker starts (default: 0.2)")
    p_batch.add_argument("--out-dir", help="Default output directory for jobs without explicit 'out'")
    p_batch.add_argument("--no-wait", action="store_true", help="Return immediately after async submissions")
    p_batch.add_argument("--wait-timeout", type=float, help="Max wait seconds for async tasks")
    p_batch.add_argument("--dry-run", action="store_true", help="Preview all batch requests without calling APIs")
    p_batch.add_argument("--json", action="store_true", help="Output formatted JSON")
    p_batch.set_defaults(func=cmd_batch)

    p_stat = sub.add_parser("status", help="Check async task status once")
    p_stat.add_argument("--provider", help="Provider ID (auto-inferred from history if omitted)")
    p_stat.add_argument("--task-id", required=True)
    p_stat.add_argument("--model", help="Optional model override if poll URL depends on {{model}}")
    p_stat.add_argument("--json", action="store_true")
    p_stat.set_defaults(func=cmd_status)

    p_wait = sub.add_parser("wait", help="Poll an async task until completion")
    p_wait.add_argument("--provider", help="Provider ID (auto-inferred from history if omitted)")
    p_wait.add_argument("--task-id", required=True)
    p_wait.add_argument("--model", help="Optional model override if poll URL depends on {{model}}")
    p_wait.add_argument("--out", help="Output directory, file path, or template")
    p_wait.add_argument("--wait-timeout", type=float)
    p_wait.add_argument("--json", action="store_true")
    p_wait.set_defaults(func=cmd_wait)

    p_hist = sub.add_parser("history", help="Inspect recent async task submissions and statuses")
    p_hist.add_argument("--limit", type=int, default=20, help="Max tasks to return (default 20)")
    p_hist.add_argument("--provider", help="Filter by provider ID")
    p_hist.add_argument("--task-id", help="Filter by task ID")
    p_hist.add_argument("--json", action="store_true")
    p_hist.set_defaults(func=cmd_history)

    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except ApiError as exc:
        err = {"status": "error", "message": str(exc), "status_code": exc.status_code}
        if getattr(args, "json", False):
            print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
