"""Unit and CLI integration tests for Media Hub."""

from __future__ import annotations

import base64
import contextlib
import http.client
import io
import json
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import media_cli
from adapters import async_rest, cli_bridge, custom, openai_chat, openai_images
from utils import (
    ApiError,
    check_provider_readiness,
    download_file,
    extract_path,
    http_json,
    load_env_layers,
    load_prompt_text,
    load_providers_config,
    parse_extra_params,
    read_history,
    render_template,
    resolve_size_from_aspect_ratio,
    save_base64_data,
)


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.status = status
        self.headers = headers or {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _make_http_error(url: str, code: int, body: bytes = b'{"error":"boom"}') -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url=url, code=code, msg=f"HTTP {code}", hdrs={}, fp=io.BytesIO(body))


class TestMediaHubCore(unittest.TestCase):
    def test_resume_is_scoped_to_provider_even_when_task_ids_collide(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history = Path(tmp) / "history.jsonl"
            events = [
                {"provider": "a", "task_id": "42", "model": "a1", "prompt": "first"},
                {"provider": "b", "task_id": "42", "model": "b1", "prompt": "second"},
                {"provider": "a", "task_id": "42", "status": "completed", "outputs": ["a.png"]},
                {"provider": "b", "task_id": "43", "model": "b2"},
            ]
            history.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
            tasks = read_history(history, task_id="42")
            self.assertEqual(tasks, [{**events[0], **events[2]}, events[1]])
            self.assertEqual(read_history(history, provider="b", task_id="42", limit=1), [events[1]])
            self.assertEqual(read_history(history, limit=1), [events[3]])

            cfg = {"defaults": {"history_file": str(history)}, "providers": {
                p: {"protocol": "async_rest", "base_url": "https://example.com",
                    "poll": {"path": "/{{model}}/tasks/{{task_id}}", "status_path": "state"}}
                for p in ("a", "b")
            }}
            with patch.object(media_cli, "_load_runtime", return_value=(cfg, {})), \
                    patch.object(async_rest, "http_json", return_value={"state": "queued"}) as http:
                for command in ("status", "wait"):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        code = media_cli.main([command, "--task-id", "42", "--json"])
                    self.assertEqual(code, 1)
                    self.assertIn("--provider", json.loads(err.getvalue())["message"])
                http.assert_not_called()
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(media_cli.main(["status", "--task-id", "42", "--provider", "b"]), 0)
                    self.assertEqual(http.call_args.args[1], "https://example.com/b1/tasks/42")
                    self.assertEqual(media_cli.main(["wait", "--task-id", "42", "--provider", "a",
                                                     "--wait-timeout", "0"]), 2)
                    self.assertEqual(http.call_args.args[1], "https://example.com/a1/tasks/42")
                    self.assertEqual(media_cli.main(["status", "--task-id", "43"]), 0)
                    self.assertEqual(http.call_args.args[1], "https://example.com/b2/tasks/43")

    def test_extract_path_wildcard_and_render_template(self) -> None:
        payload = {
            "data": {
                "items": [
                    {"url": "https://example.com/a.mp4"},
                    {"url": "https://example.com/b.mp4"},
                ],
                "task_id": "t-123",
            }
        }
        self.assertEqual(extract_path(payload, "data.task_id"), "t-123")
        self.assertEqual(extract_path(payload, "data.items.0.url"), "https://example.com/a.mp4")
        self.assertEqual(
            extract_path(payload, "data.items.*.url"),
            ["https://example.com/a.mp4", "https://example.com/b.mp4"],
        )
        self.assertIsNone(extract_path(payload, "data.items.5.url"))

        rendered = render_template(
            {"prompt": "{{prompt}}", "duration": "{{duration}}", "image_url": "{{first_frame}}", "images": "{{images}}"},
            {"prompt": "cat", "duration": 0, "first_frame": None, "images": []},
            omit_empty=True,
        )
        self.assertEqual(rendered, {"prompt": "cat", "duration": 0})

    def test_deep_merge_providers_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "skill"
            cwd = root / "proj"
            skill.mkdir()
            (cwd / ".media-hub").mkdir(parents=True)

            (skill / "providers.yaml").write_text(
                "defaults:\n"
                "  timeout_sec: 120\n"
                "  output_dir: ./outputs/media-hub\n"
                "providers:\n"
                "  p1:\n"
                "    type: image\n"
                "    protocol: openai_images\n"
                "    defaults:\n"
                "      size: 1024x1024\n"
                "      quality: high\n",
                encoding="utf-8",
            )
            (cwd / ".media-hub" / "providers.yaml").write_text(
                "defaults:\n"
                "  timeout_sec: 60\n"
                "providers:\n"
                "  p1:\n"
                "    defaults:\n"
                "      size: 512x512\n",
                encoding="utf-8",
            )
            with patch("pathlib.Path.home", return_value=root / "empty_home"):
                cfg = load_providers_config(skill, cwd)

            self.assertEqual(cfg["defaults"]["timeout_sec"], 60)
            self.assertEqual(cfg["defaults"]["output_dir"], "./outputs/media-hub")
            self.assertEqual(cfg["providers"]["p1"]["defaults"]["size"], "512x512")
            self.assertEqual(cfg["providers"]["p1"]["defaults"]["quality"], "high")

    def test_env_precedence_and_readiness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "skill"
            cwd = root / "proj"
            skill.mkdir()
            (cwd / ".media-hub").mkdir(parents=True)
            (skill / ".env").write_text("TEST_KEY=from_skill\nONLY_SKILL=1\n", encoding="utf-8")
            (cwd / ".media-hub" / ".env").write_text("TEST_KEY=from_cwd\n", encoding="utf-8")

            with patch.dict("os.environ", {"TEST_KEY": "from_process"}, clear=False):
                env = load_env_layers(skill, cwd)
                self.assertEqual(env["TEST_KEY"], "from_process")
                self.assertEqual(env["ONLY_SKILL"], "1")

            ready, missing = check_provider_readiness(
                {"base_url": "${MISSING_URL}", "auth": {"key_env": "MISSING_KEY"}},
                {},
            )
            self.assertFalse(ready)
            self.assertEqual(missing, ["MISSING_KEY", "MISSING_URL"])

    def test_output_collision_free_and_template(self) -> None:
        png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n123").decode("ascii")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "dir"
            out_dir.mkdir()
            p1 = save_base64_data(png_b64, out_dir, prefix="img", index=1)
            p2 = save_base64_data(png_b64, out_dir, prefix="img", index=1)
            self.assertNotEqual(p1, p2)

            tpl_target = Path(tmp) / "tpl" / "frame_{index}{ext}"
            p3 = save_base64_data(png_b64, tpl_target, prefix="img", index=2)
            self.assertEqual(p3.name, "frame_02.png")
            self.assertTrue(p3.is_file())

    def test_parse_extra_params_json_and_at_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "ref.png"
            f.write_bytes(b"\x89PNG\r\n\x1a\n")
            parsed = parse_extra_params(["seed=42", "flag=true", f"ref=@{f}", "label=hello world"])
            self.assertEqual(parsed["seed"], 42)
            self.assertIs(parsed["flag"], True)
            self.assertTrue(parsed["ref"].startswith("data:image/png;base64,"))
            self.assertEqual(parsed["label"], "hello world")

    def test_http_retry_429_but_never_502_on_post(self) -> None:
        calls = {"count": 0}

        def fake_429_then_ok(req, timeout=120):
            calls["count"] += 1
            if calls["count"] == 1:
                raise _make_http_error(req.full_url, 429)
            return _FakeHTTPResponse(b'{"ok": true}')

        with patch("urllib.request.urlopen", side_effect=fake_429_then_ok), patch("time.sleep"):
            res = http_json("POST", "https://api.example.com/gen", json_body={"a": 1})
            self.assertEqual(res, {"ok": True})
            self.assertEqual(calls["count"], 2)

        calls["count"] = 0

        def fake_502(req, timeout=120):
            calls["count"] += 1
            raise _make_http_error(req.full_url, 502)

        with patch("urllib.request.urlopen", side_effect=fake_502), patch("time.sleep"):
            with self.assertRaises(ApiError) as cm:
                http_json("POST", "https://api.example.com/gen", json_body={"a": 1})
            self.assertEqual(cm.exception.status_code, 502)
            self.assertEqual(calls["count"], 1)

    def test_openai_images_b64_multi_image_multipart_mask_and_dry_run(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nfake"
        b64 = base64.b64encode(png_bytes).decode("ascii")
        resp_body = json.dumps({"data": [{"b64_json": b64}]}).encode("utf-8")

        captured_requests: list[tuple[str, bytes | None, dict[str, str]]] = []

        def fake_urlopen(req, timeout=120):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            captured_requests.append((req.full_url, req.data, hdrs))
            return _FakeHTTPResponse(resp_body)

        cfg = {
            "type": "image",
            "protocol": "openai_images",
            "base_url": "${IMG_BASE}",
            "model": "gpt-image-1",
            "image_input_mode": "multipart",
            "auth": {"header": "Authorization", "prefix": "Bearer ", "key_env": "IMG_KEY"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            src1 = Path(tmp) / "input1.png"
            src2 = Path(tmp) / "input2.png"
            mask = Path(tmp) / "mask.png"
            for p in (src1, src2, mask):
                p.write_bytes(png_bytes)
            ctx = {
                "provider_id": "test_img",
                "env": {"IMG_BASE": "https://api.example.com", "IMG_KEY": "sk-secret123456"},
                "output_dir": str(out_dir),
                "history_file": str(Path(tmp) / "history.jsonl"),
                "timeout_sec": 30,
            }
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                dry = openai_images.run(cfg, {"prompt": "preview", "dry_run": True}, ctx)
                self.assertEqual(dry["status"], "dry_run")
                self.assertEqual(len(captured_requests), 0)
                self.assertNotIn("secret123456", dry["request"]["headers"]["Authorization"])

                res = openai_images.run(cfg, {"prompt": "draw a tree", "n": 2, "extra_params": {"seed": 7}}, ctx)
                self.assertEqual(res["status"], "completed")
                self.assertTrue(Path(res["outputs"][0]).is_file())
                self.assertTrue(captured_requests[0][0].endswith("/v1/images/generations"))
                self.assertIn("media-hub/", captured_requests[0][2]["user-agent"])
                body0 = json.loads(captured_requests[0][1].decode("utf-8"))
                self.assertEqual(body0["n"], 2)
                self.assertEqual(body0["seed"], 7)

                res_edit = openai_images.run(
                    cfg,
                    {"prompt": "combine", "image": [str(src1), str(src2)], "mask": str(mask), "n": 2},
                    ctx,
                )
                self.assertEqual(res_edit["status"], "completed")
                self.assertTrue(captured_requests[1][0].endswith("/v1/images/edits"))
                self.assertIn("multipart/form-data", captured_requests[1][2]["content-type"])
                multipart_blob = captured_requests[1][1] or b""
                self.assertIn(b'name="image[]"', multipart_blob)
                self.assertIn(b'name="mask"', multipart_blob)
                self.assertIn(b'name="n"\r\n\r\n2', multipart_blob)

    def test_openai_chat_extra_body_inline_data_and_html_guard(self) -> None:
        img_bytes = b"fake-jpeg-bytes"
        chat_json = json.dumps(
            {
                "choices": [
                    {
                        "message": {
                            "content": "Here is your image: ![result](https://cdn.example.com/pic.jpg)."
                        }
                    }
                ]
            }
        ).encode("utf-8")
        captured_body: list[dict] = []

        def fake_urlopen(req, timeout=120):
            if req.full_url.endswith("/v1/chat/completions"):
                captured_body.append(json.loads(req.data.decode("utf-8")))
                return _FakeHTTPResponse(chat_json)
            return _FakeHTTPResponse(img_bytes, headers={"Content-Type": "image/jpeg"})

        cfg = {
            "type": "image",
            "protocol": "openai_chat",
            "base_url": "https://relay.example.com",
            "model": "gemini-image",
            "auth": {"key_env": "RELAY_KEY"},
            "extra_body": {
                "modalities": ["image", "text"],
                "image_config": {"aspect_ratio": "{{aspect_ratio}}"},
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = {
                "provider_id": "relay",
                "env": {"RELAY_KEY": "sk-relay"},
                "output_dir": str(Path(tmp) / "out"),
                "history_file": str(Path(tmp) / "history.jsonl"),
                "timeout_sec": 30,
            }
            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                res = openai_chat.run(cfg, {"prompt": "sunset", "aspect_ratio": "16:9"}, ctx)
                self.assertEqual(len(res["outputs"]), 1)
                self.assertEqual(Path(res["outputs"][0]).read_bytes(), img_bytes)
                self.assertEqual(captured_body[0]["modalities"], ["image", "text"])
                self.assertEqual(captured_body[0]["image_config"], {"aspect_ratio": "16:9"})

            # HTML guard on download_file
            with patch(
                "urllib.request.urlopen",
                return_value=_FakeHTTPResponse(b"<html>403</html>", headers={"Content-Type": "text/html; charset=utf-8"}),
            ):
                with self.assertRaises(ApiError):
                    download_file("https://example.com/not-an-image", Path(tmp))

    def test_async_rest_headers_poll_resilience_timeout_and_history(self) -> None:
        video_bytes = b"fake-mp4-data"
        poll_calls = {"count": 0}
        seen_headers: dict[str, dict[str, str]] = {}

        def fake_urlopen(req, timeout=120):
            hdrs = {k.lower(): v for k, v in req.header_items()}
            if req.full_url.endswith("/v1/videos/generations"):
                seen_headers["submit"] = hdrs
                return _FakeHTTPResponse(json.dumps({"data": {"task_id": "vid-99"}}).encode("utf-8"))
            if req.full_url.endswith("/v1/videos/tasks/vid-99"):
                seen_headers["poll"] = hdrs
                poll_calls["count"] += 1
                if poll_calls["count"] == 1:
                    raise _make_http_error(req.full_url, 502)
                if poll_calls["count"] == 2:
                    return _FakeHTTPResponse(json.dumps({"data": {"status": "processing"}}).encode("utf-8"))
                return _FakeHTTPResponse(
                    json.dumps(
                        {"data": {"status": "succeeded", "items": [{"url": "https://cdn.example.com/out.mp4"}]}}
                    ).encode("utf-8")
                )
            seen_headers["download"] = hdrs
            return _FakeHTTPResponse(video_bytes, headers={"Content-Type": "video/mp4"})

        cfg = {
            "type": "video",
            "protocol": "async_rest",
            "base_url": "https://vid.example.com",
            "model": "v1",
            "auth": {"key_env": "VID_KEY"},
            "submit": {
                "method": "POST",
                "path": "/v1/videos/generations",
                "extra_headers": {"X-Submit-Header": "sub-{{model}}"},
                "body_template": {"model": "{{model}}", "prompt": "{{prompt}}", "duration": "{{duration}}"},
                "omit_empty": True,
                "task_id_path": "data.task_id",
            },
            "poll": {
                "method": "GET",
                "path": "/v1/videos/tasks/{{task_id}}",
                "extra_headers": {"X-Poll-Header": "poll-{{task_id}}"},
                "interval_sec": 0.01,
                "timeout_sec": 5,
                "status_path": "data.status",
                "done_values": ["succeeded"],
                "fail_values": ["failed"],
                "output_urls_path": "data.items.*.url",
                "download_auth": True,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            hist = Path(tmp) / "history.jsonl"
            ctx = {
                "provider_id": "vid_vendor",
                "env": {"VID_KEY": "ak-vid"},
                "output_dir": str(Path(tmp) / "out"),
                "history_file": str(hist),
                "timeout_sec": 30,
            }
            with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
                res = async_rest.run(cfg, {"prompt": "ocean waves", "duration": 5}, ctx)
                self.assertEqual(res["status"], "completed")
                self.assertEqual(res["task_id"], "vid-99")
                self.assertTrue(res["outputs"][0].endswith(".mp4"))
                self.assertEqual(Path(res["outputs"][0]).read_bytes(), video_bytes)
                self.assertEqual(seen_headers["submit"]["x-submit-header"], "sub-v1")
                self.assertEqual(seen_headers["poll"]["x-poll-header"], "poll-vid-99")
                self.assertEqual(seen_headers["download"]["authorization"], "Bearer ak-vid")

                consolidated = read_history(hist)
                self.assertEqual(len(consolidated), 1)
                self.assertEqual(consolidated[0]["task_id"], "vid-99")
                self.assertEqual(consolidated[0]["status"], "completed")

    def test_cli_doctor_show_auto_route_dry_run_history_and_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            (proj / ".media-hub").mkdir(parents=True)
            hist_file = root / "history.jsonl"

            (proj / ".media-hub" / "providers.yaml").write_text(
                f"defaults:\n"
                f"  history_file: {hist_file.as_posix()}\n"
                f"providers:\n"
                f"  fast_img:\n"
                f"    enabled: true\n"
                f"    type: image\n"
                f"    protocol: openai_images\n"
                f"    priority: 50\n"
                f"    base_url: https://fast.example.com\n"
                f"    model: flux\n"
                f"    capabilities: [t2i]\n"
                f"    auth:\n"
                f"      key_env: FAST_KEY\n"
                f"  slow_vid:\n"
                f"    enabled: true\n"
                f"    type: video\n"
                f"    protocol: async_rest\n"
                f"    base_url: https://vid.example.com\n"
                f"    model: v1\n"
                f"    capabilities: [t2v]\n"
                f"    auth:\n"
                f"      key_env: SLOW_VID_KEY\n"
                f"    submit:\n"
                f"      path: /submit\n"
                f"      body_template:\n"
                f"        prompt: '{{{{prompt}}}}'\n"
                f"      task_id_path: id\n"
                f"    poll:\n"
                f"      path: /tasks/{{{{task_id}}}}\n"
                f"      interval_sec: 0.01\n"
                f"      timeout_sec: 0.01\n"
                f"      status_path: status\n"
                f"      done_values: [done]\n"
                f"      fail_values: [failed]\n"
                f"      output_urls_path: url\n",
                encoding="utf-8",
            )

            def run_cli(argv: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch("pathlib.Path.cwd", return_value=proj),
                    patch("pathlib.Path.home", return_value=root / "home"),
                    patch.dict("os.environ", extra_env or {}, clear=False),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = media_cli.main(argv)
                return code, stdout.getvalue(), stderr.getvalue()

            # show works without secrets
            code, out, _ = run_cli(["show", "--provider", "fast_img", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["id"], "fast_img")

            # dry-run works even when key is missing, reporting ready=False
            code, out, _ = run_cli(["generate", "--provider", "fast_img", "--prompt", "hi", "--dry-run", "--json"])
            self.assertEqual(code, 0)
            dry_json = json.loads(out)
            self.assertEqual(dry_json["status"], "dry_run")
            self.assertIs(dry_json["ready"], False)

            # auto-routing picks ready fast_img
            code, out, _ = run_cli(
                ["generate", "--prompt", "hi", "--dry-run", "--json"],
                extra_env={"FAST_KEY": "sk-123"},
            )
            self.assertEqual(code, 0)
            auto_json = json.loads(out)
            self.assertEqual(auto_json["provider"], "fast_img")
            self.assertIs(auto_json["auto_selected"], True)

            # async wait timeout returns exit code 2 (still running, not error)
            def fake_still_running(req, timeout=120):
                if req.full_url.endswith("/submit"):
                    return _FakeHTTPResponse(b'{"id": "job-42"}')
                return _FakeHTTPResponse(b'{"status": "queued"}')

            with patch("urllib.request.urlopen", side_effect=fake_still_running), patch("time.sleep"):
                code, out, _ = run_cli(
                    ["generate", "--provider", "slow_vid", "--prompt", "waves", "--wait-timeout", "0", "--json"],
                    extra_env={"SLOW_VID_KEY": "sk-vid"},
                )
            self.assertEqual(code, media_cli.EXIT_RUNNING)
            self.assertEqual(json.loads(out)["task_id"], "job-42")

            # history lists job-42
            code, out, _ = run_cli(["history", "--json"])
            self.assertEqual(code, 0)
            tasks = json.loads(out)["tasks"]
            self.assertEqual(tasks[0]["task_id"], "job-42")
            self.assertEqual(tasks[0]["status"], "running")

            # status without --provider auto-infers slow_vid from history
            with patch("urllib.request.urlopen", side_effect=fake_still_running):
                code, out, _ = run_cli(
                    ["status", "--task-id", "job-42", "--json"],
                    extra_env={"SLOW_VID_KEY": "sk-vid"},
                )
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["provider"], "slow_vid")

            # init creates user .env and providers.yaml idempotently without overwriting
            code, out, _ = run_cli(["init", "--json"])
            self.assertEqual(code, 0)
            init1 = json.loads(out)
            self.assertEqual(len(init1["created"]), 2)
            self.assertEqual(init1["skipped"], [])

            code, out, _ = run_cli(["init", "--json"])
            self.assertEqual(code, 0)
            init2 = json.loads(out)
            self.assertEqual(init2["created"], [])
            self.assertEqual(len(init2["skipped"]), 2)

    def test_empty_nested_dict_omitted_and_dot_params(self) -> None:
        rendered = render_template(
            {
                "modalities": ["image", "text"],
                "image_config": {"aspect_ratio": "{{aspect_ratio}}"},
            },
            {"aspect_ratio": None},
            omit_empty=True,
        )
        self.assertEqual(rendered, {"modalities": ["image", "text"]})

        nested = parse_extra_params(["input.seed=42", "input.cfg=7.5"])
        self.assertEqual(nested, {"input": {"seed": 42, "cfg": 7.5}})

    def test_remote_disconnected_retried_on_get_and_wrapped_on_post(self) -> None:
        calls = {"count": 0}

        def fake_disconnect_then_ok(req, timeout=120):
            calls["count"] += 1
            if calls["count"] == 1:
                raise http.client.RemoteDisconnected("closed")
            return _FakeHTTPResponse(b'{"ok": true}')

        with patch("urllib.request.urlopen", side_effect=fake_disconnect_then_ok), patch("time.sleep"):
            res = http_json("GET", "https://api.example.com/status", retry_network=True)
            self.assertEqual(res, {"ok": True})
            self.assertEqual(calls["count"], 2)

        with patch("urllib.request.urlopen", side_effect=http.client.RemoteDisconnected("closed")):
            with self.assertRaises(ApiError):
                http_json("POST", "https://api.example.com/submit", json_body={"a": 1})

    def test_async_rest_two_step_result_url_and_no_duplicate_extra_params(self) -> None:
        video_bytes = b"fal-mp4"
        submitted_bodies: list[dict] = []

        def fake_urlopen(req, timeout=120):
            if req.full_url == "https://queue.fal.run/fal-ai/kling":
                submitted_bodies.append(json.loads(req.data.decode("utf-8")))
                return _FakeHTTPResponse(b'{"request_id": "req-7"}')
            if req.full_url == "https://queue.fal.run/fal-ai/kling/requests/req-7/status":
                return _FakeHTTPResponse(
                    b'{"status": "COMPLETED", "response_url": "https://queue.fal.run/fal-ai/kling/requests/req-7"}'
                )
            if req.full_url == "https://queue.fal.run/fal-ai/kling/requests/req-7":
                return _FakeHTTPResponse(b'{"video": {"url": "https://cdn.fal.media/out.mp4"}}')
            return _FakeHTTPResponse(video_bytes, headers={"Content-Type": "video/mp4"})

        cfg = {
            "type": "video",
            "protocol": "async_rest",
            "base_url": "https://queue.fal.run",
            "model": "fal-ai/kling",
            "auth": {"prefix": "Key ", "key_env": "FAL_KEY"},
            "submit": {
                "path": "/{{model}}",
                "body_template": {"prompt": "{{prompt}}", "nested": {"seed": "{{seed}}"}},
                "omit_empty": True,
                "task_id_path": "request_id",
            },
            "poll": {
                "path": "/{{model}}/requests/{{task_id}}/status",
                "interval_sec": 0.01,
                "timeout_sec": 5,
                "status_path": "status",
                "done_values": ["COMPLETED"],
                "fail_values": ["FAILED"],
                "result_url_path": "response_url",
                "output_urls_path": "video.url",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            ctx = {
                "provider_id": "fal",
                "env": {"FAL_KEY": "fal-secret"},
                "output_dir": str(Path(tmp) / "out"),
                "history_file": str(Path(tmp) / "history.jsonl"),
                "timeout_sec": 30,
            }
            with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch("time.sleep"):
                res = async_rest.run(
                    cfg,
                    {"prompt": "clouds", "extra_params": {"seed": 99, "cfg_scale": 6.5}},
                    ctx,
                )
                self.assertEqual(res["status"], "completed")
                self.assertEqual(Path(res["outputs"][0]).read_bytes(), video_bytes)
                # 'seed' was consumed by body_template and NOT duplicated at top level; 'cfg_scale' was merged
                self.assertEqual(submitted_bodies[0], {"prompt": "clouds", "nested": {"seed": 99}, "cfg_scale": 6.5})

    def test_openai_chat_prefers_structured_images_over_text_links(self) -> None:
        raw = {
            "choices": [
                {
                    "message": {
                        "images": [{"image_url": {"url": "https://cdn.example.com/generated.png"}}],
                        "content": "See docs at https://docs.example.com/image-guide for details.",
                    }
                }
            ]
        }
        extracted = openai_chat._extract_candidate_items(raw)
        self.assertEqual(extracted, [("url", "https://cdn.example.com/generated.png")])

    def test_prompt_files_and_aspect_ratio_size_mapping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_style = Path(tmp) / "style.md"
            p_scene = Path(tmp) / "scene.md"
            p_style.write_text("Flat editorial vector style.", encoding="utf-8")
            p_scene.write_text("A minimalist bridge at dawn.", encoding="utf-8")

            combined = load_prompt_text("Warm palette.", [str(p_style), str(p_scene)])
            self.assertEqual(combined, "Flat editorial vector style.\n\nA minimalist bridge at dawn.\n\nWarm palette.")

            with self.assertRaises(ApiError):
                load_prompt_text(None, None)

        self.assertEqual(resolve_size_from_aspect_ratio(None, "16:9", {}), "1536x1024")
        self.assertEqual(resolve_size_from_aspect_ratio(None, "3:4", {}), "1024x1536")
        self.assertEqual(
            resolve_size_from_aspect_ratio(None, "16:9", {"aspect_ratio_sizes": {"16:9": "1792x1024"}}),
            "1792x1024",
        )
        # Explicit size always wins over aspect_ratio
        self.assertEqual(resolve_size_from_aspect_ratio("512x512", "16:9", {}), "512x512")

    def test_cli_prompt_file_ar_alias_and_batch_execution(self) -> None:
        png_bytes = b"\x89PNG\r\n\x1a\nbatch"
        b64 = base64.b64encode(png_bytes).decode("ascii")
        ok_resp = json.dumps({"data": [{"b64_json": b64}]}).encode("utf-8")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "proj"
            prompts_dir = proj / "prompts"
            (proj / ".media-hub").mkdir(parents=True)
            prompts_dir.mkdir(parents=True)

            (prompts_dir / "style.md").write_text("Clean editorial illustration.", encoding="utf-8")
            (prompts_dir / "01.md").write_text("Cover scene with lighthouse.", encoding="utf-8")
            (prompts_dir / "02.md").write_text("Architecture diagram.", encoding="utf-8")

            (proj / ".media-hub" / "providers.yaml").write_text(
                "providers:\n"
                "  img_fast:\n"
                "    enabled: true\n"
                "    type: image\n"
                "    protocol: openai_images\n"
                "    base_url: https://img.example.com\n"
                "    model: gpt-image-1\n"
                "    capabilities: [t2i]\n"
                "    auth:\n"
                "      key_env: IMG_FAST_KEY\n",
                encoding="utf-8",
            )

            manifest_path = prompts_dir / "jobs.yaml"
            manifest_path.write_text(
                f"defaults:\n"
                f"  provider: img_fast\n"
                f"  prompt_file: style.md\n"
                f"  aspect_ratio: '16:9'\n"
                f"  out_dir: {(proj / 'batch_out').as_posix()}\n"
                f"jobs:\n"
                f"  - id: cover\n"
                f"    prompt_file: 01.md\n"
                f"    out: {(proj / 'batch_out' / 'cover.png').as_posix()}\n"
                f"  - id: diagram\n"
                f"    prompt_file: 02.md\n"
                f"    aspect_ratio: '3:4'\n"
                f"  - id: broken\n"
                f"    prompt_file: does_not_exist.md\n",
                encoding="utf-8",
            )

            def run_cli(argv: list[str], extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
                stdout = io.StringIO()
                stderr = io.StringIO()
                with (
                    patch("pathlib.Path.cwd", return_value=proj),
                    patch("pathlib.Path.home", return_value=root / "home"),
                    patch.dict("os.environ", extra_env or {}, clear=False),
                    contextlib.redirect_stdout(stdout),
                    contextlib.redirect_stderr(stderr),
                ):
                    code = media_cli.main(argv)
                return code, stdout.getvalue(), stderr.getvalue()

            # Single generate with repeatable --prompt-file and --ar alias
            code, out, _ = run_cli(
                [
                    "generate",
                    "--provider",
                    "img_fast",
                    "--prompt-file",
                    str(prompts_dir / "style.md"),
                    "--prompt-file",
                    str(prompts_dir / "01.md"),
                    "--ar",
                    "16:9",
                    "--dry-run",
                    "--json",
                ],
                extra_env={"IMG_FAST_KEY": "sk-ok"},
            )
            self.assertEqual(code, 0)
            single = json.loads(out)
            self.assertEqual(single["request"]["body"]["size"], "1536x1024")
            self.assertIn("Clean editorial illustration.", single["request"]["body"]["prompt"])
            self.assertIn("Cover scene with lighthouse.", single["request"]["body"]["prompt"])

            # Concurrent batch with partial failure isolation
            with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(ok_resp)):
                code, out, _ = run_cli(
                    ["batch", "--manifest", str(manifest_path), "--concurrency", "2", "--delay", "0", "--json"],
                    extra_env={"IMG_FAST_KEY": "sk-ok"},
                )
            self.assertEqual(code, media_cli.EXIT_ERROR)
            report = json.loads(out)
            self.assertEqual(report["status"], "partial")
            self.assertEqual(report["total"], 3)
            self.assertEqual(report["succeeded"], 2)
            self.assertEqual(report["failed"], 1)
            self.assertEqual([r["id"] for r in report["results"]], ["cover", "diagram", "broken"])
            self.assertTrue((proj / "batch_out" / "cover.png").is_file())
            self.assertEqual(report["results"][2]["status"], "error")

    def test_idempotency_header_and_delayed_output_url_grace_polling(self) -> None:
        # 1) openai_images attaches idempotency_header (e.g. X-Request-Id)
        img_cfg = {
            "type": "image",
            "protocol": "openai_images",
            "base_url": "https://api.example.com",
            "model": "gpt-image-2-5-flare",
            "idempotency_header": "X-Request-Id",
            "auth": {"key_env": "K"},
        }
        ctx = {
            "provider_id": "idem_img",
            "env": {"K": "sk-test"},
            "output_dir": "./out",
            "history_file": "./h.jsonl",
            "timeout_sec": 30,
        }
        dry = openai_images.run(img_cfg, {"prompt": "apple", "dry_run": True}, ctx)
        self.assertIn("X-Request-Id", dry["request"]["headers"])
        self.assertTrue(len(dry["request"]["headers"]["X-Request-Id"]) >= 32)

        # 2) async_rest waits gracefully when completed arrives before video_url is written
        poll_calls = {"count": 0}
        video_bytes = b"delayed-mp4"

        def fake_delayed(req, timeout=120):
            if req.full_url.endswith("/gen"):
                return _FakeHTTPResponse(b'{"data": {"id": "t-grace"}}')
            if req.full_url.endswith("/tasks/t-grace"):
                poll_calls["count"] += 1
                if poll_calls["count"] < 3:
                    return _FakeHTTPResponse(b'{"data": {"status": "completed", "video_url": ""}}')
                return _FakeHTTPResponse(
                    b'{"data": {"status": "completed", "video_url": "https://cdn.example.com/v.mp4"}}'
                )
            return _FakeHTTPResponse(video_bytes, headers={"Content-Type": "video/mp4"})

        vid_cfg = {
            "type": "video",
            "protocol": "async_rest",
            "base_url": "https://api.example.com",
            "model": "seedance2.0mini",
            "auth": {"key_env": "K"},
            "submit": {"path": "/gen", "body_template": {"prompt": "{{prompt}}"}, "task_id_path": "data.id"},
            "poll": {
                "path": "/tasks/{{task_id}}",
                "interval_sec": 0.01,
                "timeout_sec": 5,
                "output_grace_polls": 4,
                "status_path": "data.status",
                "done_values": ["completed"],
                "fail_values": ["failed"],
                "output_urls_path": "data.video_url",
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            vctx = {
                "provider_id": "grace_vid",
                "env": {"K": "sk-test"},
                "output_dir": str(Path(tmp) / "out"),
                "history_file": str(Path(tmp) / "h.jsonl"),
                "timeout_sec": 30,
            }
            with patch("urllib.request.urlopen", side_effect=fake_delayed), patch("time.sleep"):
                res = async_rest.run(vid_cfg, {"prompt": "river"}, vctx)
                self.assertEqual(res["status"], "completed")
                self.assertEqual(poll_calls["count"], 3)
                self.assertEqual(Path(res["outputs"][0]).read_bytes(), video_bytes)

    def test_cli_bridge_readiness_dry_run_json_and_filesystem_fallback(self) -> None:
        # 1) Readiness checks binary availability without requiring API keys
        missing_cfg = {"protocol": "cli_bridge", "type": "image", "cli": {"binary": "nonexistent_cli_xyz_999"}}
        ready, missing = check_provider_readiness(missing_cfg, {})
        self.assertFalse(ready)
        self.assertEqual(missing, ["cli:nonexistent_cli_xyz_999"])

        py_cfg_ready = {"protocol": "cli_bridge", "type": "image", "cli": {"binary": sys.executable}}
        ready, missing = check_provider_readiness(py_cfg_ready, {})
        self.assertTrue(ready)
        self.assertEqual(missing, [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ref1 = root / "a.png"
            ref2 = root / "b.png"
            ref1.write_bytes(b"\x89PNG\r\n\x1a\na")
            ref2.write_bytes(b"\x89PNG\r\n\x1a\nb")

            # 2) Dry-run expands optional_args (including repeatable image refs) and stdin_template
            dry_cfg = {
                "type": "image",
                "protocol": "cli_bridge",
                "cli": {
                    "binary": sys.executable,
                    "args": ["-c", "pass", "{{prompt}}", "{{out_file}}"],
                    "optional_args": {
                        "model": ["-m", "{{model}}"],
                        "image": ["--image", "@{{image}}"],
                    },
                    "stdin_template": "PROMPT={{prompt}}",
                },
            }
            ctx = {
                "provider_id": "bridge_test",
                "env": {},
                "output_dir": str(root / "out"),
                "history_file": str(root / "h.jsonl"),
                "timeout_sec": 30,
            }
            dry = cli_bridge.run(
                dry_cfg,
                {"prompt": "sunset", "image": [str(ref1), str(ref2)], "dry_run": True},
                ctx,
            )
            self.assertEqual(dry["status"], "dry_run")
            self.assertTrue(dry["request"]["binary_found"])
            self.assertNotIn("-m", dry["request"]["command"])
            self.assertEqual(dry["request"]["command"].count("--image"), 2)
            self.assertEqual(dry["request"]["stdin"], "PROMPT=sunset")

            # 3) Real subprocess execution: JSON stdout extraction + task_id
            json_script = (
                "import json, pathlib, sys; "
                "out = pathlib.Path(sys.argv[1]); "
                "out.write_bytes(b'PNGDATA'); "
                "print(json.dumps({'id': 'cli-job-7', 'saved': [str(out)]}))"
            )
            json_cfg = {
                "type": "image",
                "protocol": "cli_bridge",
                "cli": {
                    "binary": sys.executable,
                    "args": ["-c", json_script, "{{out_file}}"],
                    "output_json_path": "saved",
                    "task_id_json_path": "id",
                },
            }
            res_json = cli_bridge.run(json_cfg, {"prompt": "forest"}, ctx)
            self.assertEqual(res_json["status"], "completed")
            self.assertEqual(res_json["task_id"], "cli-job-7")
            self.assertEqual(Path(res_json["outputs"][0]).read_bytes(), b"PNGDATA")

            # 4) Real subprocess execution: stdin prompt + filesystem fallback (no JSON stdout, e.g. codex exec -)
            stdin_script = (
                "import pathlib, sys; "
                "txt = sys.stdin.read(); "
                "out = pathlib.Path(sys.argv[1]); "
                "out.write_bytes(txt.encode('utf-8'))"
            )
            fs_cfg = {
                "type": "image",
                "protocol": "cli_bridge",
                "cli": {
                    "binary": sys.executable,
                    "args": ["-c", stdin_script, "{{out_file}}"],
                    "stdin_template": "DRAW:{{prompt}}",
                },
            }
            res_fs = cli_bridge.run(fs_cfg, {"prompt": "mountain"}, ctx)
            self.assertEqual(res_fs["status"], "completed")
            self.assertEqual(Path(res_fs["outputs"][0]).read_bytes(), b"DRAW:mountain")

            # 5) Non-zero exit code raises structured ApiError
            fail_cfg = {
                "type": "image",
                "protocol": "cli_bridge",
                "cli": {"binary": sys.executable, "args": ["-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"]},
            }
            with self.assertRaises(ApiError) as cm:
                cli_bridge.run(fail_cfg, {"prompt": "x"}, ctx)
            self.assertEqual(cm.exception.status_code, 3)

    def test_custom_adapter_async_hooks(self) -> None:
        fake_mod = types.ModuleType("adapters.custom.demo_plugin")
        fake_mod.run = lambda cfg, params, ctx: {"status": "submitted", "task_id": "c-1", "outputs": []}  # type: ignore[attr-defined]
        fake_mod.check_status = lambda cfg, tid, ctx: {"state": "running", "remote_status": "queued"}  # type: ignore[attr-defined]
        fake_mod.wait_for_task = lambda cfg, tid, params, ctx: {"status": "completed", "task_id": tid, "outputs": ["/a.png"]}  # type: ignore[attr-defined]

        cfg = {"protocol": "custom", "adapter": "demo_plugin"}
        with patch.dict(sys.modules, {"adapters.custom.demo_plugin": fake_mod}):
            self.assertEqual(custom.run(cfg, {}, {})["task_id"], "c-1")
            self.assertEqual(custom.check_status(cfg, "c-1", {})["state"], "running")
            self.assertEqual(custom.wait_for_task(cfg, "c-1", {}, {})["status"], "completed")


if __name__ == "__main__":
    unittest.main()
