# Provider & Adapter Reference

## Configuration Precedence

### Environment Variables (`.env`)
Loaded from lowest to highest priority without overwriting process environment variables:
1. `~/.media-hub/.env` (user-level global secrets — recommended)
2. `<skill_dir>/.env` (skill-local, gitignored)
3. `<cwd>/.media-hub/.env` (project-specific override)
4. Process environment variables (highest priority)

### Provider Definitions (`providers.yaml`)
Deep-merged from lowest to highest priority by `defaults` and `providers.<id>`:
1. `<skill_dir>/providers.yaml` (built-in examples)
2. `~/.media-hub/providers.yaml` (user-level custom providers — survives skill updates)
3. `<cwd>/.media-hub/providers.yaml` (project-specific overrides; partial dicts like `defaults.size` or `poll.timeout_sec` deep-merge cleanly)

See [provider-templates.yaml](provider-templates.yaml) for copy-pasteable real-world templates (OpenAI, OpenRouter Gemini, SiliconFlow, Volcengine Ark / Seedream, Fal.ai).

## Common Provider Fields

- `enabled`: `true` (default) or `false`.
- `type`: `image` or `video`.
- `protocol`: `openai_images` | `openai_chat` | `async_rest` | `cli_bridge` | `custom`.
- `priority`: integer used by `--provider auto` routing (higher wins; default `0`).
- `capabilities`: list such as `["t2i", "i2i"]` or `["t2v", "i2v"]`.
- `best_for`: short human/agent routing hint.
- `image_input_mode`: `multipart` | `base64_data_url` | `url`.
- `aspect_ratio_sizes`: optional dict mapping aspect ratios (e.g. `"16:9": "1792x1024"`, `"3:4": "896x1152"`) to provider-specific pixel dimensions when `--aspect-ratio` / `--ar` is passed without `--size`.
- `idempotency_header`: optional header name (e.g. `X-Request-Id`) automatically populated with a per-request UUID on `openai_images` calls to prevent duplicate billing across `429` retries.
- `extra_headers`: static or `${ENV_VAR}` headers applied to every request.
- `extra_body`: optional dict merged into the request body (supports `{{prompt}}`, `{{model}}`, `{{size}}`, `{{aspect_ratio}}`, `{{n}}`, `{{quality}}`, with `omit_empty: true`).
- `download_auth`: `true` to reuse provider auth headers when downloading returned media URLs.
- `download_timeout_sec`: override download timeout (defaults to `>=180s` for image, `>=300s` for video).

## Batch Manifest Schema (`media_cli.py batch`)

`--manifest` accepts a `.json` or `.yaml` file containing either a list of job objects or `{ defaults, jobs }`:
```yaml
defaults:
  provider: openai_compat_image
  prompt_file: "./prompts/style.md"   # prepended to every job
  aspect_ratio: "16:9"
  concurrency: 3
  delay: 0.2
  out_dir: "./outputs/article"
jobs:
  - id: cover
    prompt_file: "./prompts/01-cover.md"
    out: "./outputs/article/01-cover.png"
  - id: diagram
    prompt: "Minimalist system architecture diagram"
    aspect_ratio: "4:3"
```
Each job executes in a bounded thread pool; individual errors are captured per job without aborting sibling jobs.

## Protocols

### 1. `openai_images`
For `/v1/images/generations` and `/v1/images/edits`:
- Uses `endpoints.generate` (default `/v1/images/generations`) and `endpoints.edit` (default `/v1/images/edits`).
- Supports repeatable `--image` (multiple references send `image[]` in `multipart` mode, or a list in JSON mode) and `--mask`.
- In `multipart` mode, remote `http(s)://` URLs and `data:` URIs are automatically materialized to a temp file before upload.
- Forwards `model`, `size`, `n`, `quality`, `defaults.response_format`, `extra_body`, and CLI `-P/--param key=value`.
- Automatically decodes `data[*].b64_json` or downloads `data[*].url`.

### 2. `openai_chat`
For gateways serving image models via `/v1/chat/completions` (e.g. OpenRouter Gemini Image):
- Sends standard `messages` payload (attaching one or more `--image` inputs as `image_url` parts).
- Supports `extra_body` (e.g. `modalities: ["image", "text"]`, `image_config: { aspect_ratio: "{{aspect_ratio}}" }`) and CLI `-P/--param`.
- Extracts images in priority order from:
  1. `choices[*].message.images` (`url`, `image_url.url`, or `b64_json`)
  2. `choices[*].message.content` list parts (`image_url` or Gemini `inline_data`)
  3. Markdown image tags `![...](...)`
  4. Raw `data:image/...;base64,...` URIs
  5. Cleaned HTTP(S) media URLs (rejects `text/html` pages)

### 3. `async_rest`
For arbitrary asynchronous video or image APIs:
- `submit`:
  - `method`: `POST` (default)
  - `path`: endpoint path (supports `{{model}}` etc.)
  - `extra_headers`: optional dict of submit-specific headers (supports `${ENV_VAR}` and `{{var}}`)
  - `body_template`: nested dict/list with `{{prompt}}`, `{{model}}`, `{{image}}`, `{{images}}`, `{{first_frame}}`, `{{last_frame}}`, `{{mask}}`, `{{aspect_ratio}}`, `{{duration}}`, `{{resolution}}`, `{{size}}`, `{{quality}}`, `{{n}}`, plus any CLI `-P/--param` keys.
  - `omit_empty`: `true` removes keys whose resolved value is `None`, `""`, or `[]`.
  - `task_id_path`: dot/index path to task ID in response JSON (e.g. `data.task_id`, `request_id`, `id`).
  - **Billing safety:** submit requests only auto-retry `HTTP 429`; they never auto-retry `5xx` or network timeouts.
- `poll`:
  - `method`: `GET` (default) or `POST`
  - `path`: supports `{{task_id}}` and `{{model}}` (recovers submitted `model` from history when resumed via `wait`/`status`)
  - `extra_headers`: optional poll-specific headers
  - `body_template`: optional JSON body for `POST` poll endpoints
  - `interval_sec`: polling interval in seconds (default `5`)
  - `timeout_sec`: max wait time before returning `status: "running"` with exit code `2`
  - `max_consecutive_errors`: transient 5xx/network errors tolerated during polling before aborting (default `3`)
  - `output_grace_polls`: extra polls allowed when remote status flips to `completed` slightly before `output_urls_path` is populated (default `6`)
  - `status_path`, `done_values`, `fail_values`, `error_path`
  - `result_url_path` or `result_path` (optional): for two-step queue APIs (such as Fal.ai) where the status endpoint only reports completion and points to a separate result URL (`response_url`) to fetch final outputs.
  - `output_urls_path` and/or `output_b64_path`: supports dot notation, list index (`items.0.url`), or `*` wildcard (`data.images.*.url`).
  - `download_auth`: `true` to send provider auth headers when downloading outputs; `download_headers` for custom headers.

### 4. `cli_bridge`
Declarative bridge for **any** local, OAuth-authenticated, or vendor CLI tool (such as `codex`, `wavespeed`, local ComfyUI/diffusers/MLX scripts) without writing Python code:
- Executes `[binary, *argv]` directly with `shell=False` (safe against shell injection across Windows/macOS/Linux).
- `doctor` and `list --ready` automatically verify `cli.binary` is installed on `PATH` (or exists as a file path); no `API_KEY` env var is required if the CLI uses its own login/OAuth session.
- Configuration fields under `cli`:
  - `binary`: executable name (e.g. `wavespeed`, `codex`, `python`) or file path.
  - `args`: list of argument templates (`{{prompt}}`, `{{model}}`, `{{out_file}}`, `{{out_dir}}`, `{{size}}`, `{{aspect_ratio}}`, `{{image}}`, `{{first_frame}}`, `{{last_frame}}`, plus `-P/--param` keys).
  - `optional_args`: mapping of `<var_name>: [flag_templates...]` appended only when `<var_name>` is non-empty; list values (e.g. repeatable `--image`) repeat the flags per item.
  - `stdin_template`: optional text piped to stdin (great for long prompts or CLIs accepting `-`).
  - `cwd`, `env`, `timeout_sec`: optional subprocess overrides.
  - Output discovery (checked in order):
    1. `output_json_path`: dot/wildcard path inside JSON stdout (e.g. `saved` or `outputs`).
    2. `output_regex`: regex capturing a file path or URL from stdout.
    3. Filesystem snapshot fallback: detects `{{out_file}}` or newly created/updated media files in `{{out_dir}}`.
  - `download_urls`: `true` (default) downloads any returned `http(s)://` URLs into `output_dir`.

### 5. `custom`
Create `scripts/adapters/custom/<adapter_name>.py` and expose:
```python
def run(provider_cfg: dict, params: dict, context: dict) -> dict:
    return {
        "status": "completed",
        "outputs": ["./outputs/..."],
        "task_id": None,
        "raw": {},
    }

# Optional for async custom adapters (enables `status` and `wait` CLI commands):
def check_status(provider_cfg: dict, task_id: str, context: dict) -> dict: ...
def wait_for_task(provider_cfg: dict, task_id: str, params: dict, context: dict) -> dict: ...
```
Set `protocol: custom` and `adapter: <adapter_name>` in `providers.yaml`.
