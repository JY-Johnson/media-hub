# Media Hub (`media-hub`)

[![CI](https://github.com/JY-Johnson/media-hub/actions/workflows/ci.yml/badge.svg)](https://github.com/JY-Johnson/media-hub/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](requirements.txt)

**Unified multi-provider AI image & video generation Agent Skill and CLI.**  
高兼容性多后端 AI 生图 / 生视频统一 Agent Skill 与命令行工具，通过声明式 `providers.yaml` 一次接入 OpenAI 图像网关、Chat 多模态出图、通用异步 REST 视频接口与自定义 Python 适配器。

---

## 核心特性

- **五类通用协议，覆盖云端 API 与本地/OAuth CLI 工具**
  - `openai_images`：OpenAI `/v1/images/generations` & `/v1/images/edits`（支持多图 `image[]`、`--mask`、`multipart` 自动下载远程图）
  - `openai_chat`：中转网关 `/v1/chat/completions` 多模态出图（支持 `modalities: ["image", "text"]`、OpenRouter Gemini `inline_data`、`msg.images` 与 Markdown 提取）
  - `async_rest`：声明式异步视频 / 图像接口（`submit → persist task_id → poll → download`，支持两步队列拉取、延迟写 URL 宽限轮询、通配符路径与鉴权下载）
  - `cli_bridge`：声明式外部 CLI 桥接（零代码对接任何本地或 OAuth 登录的官方 CLI，如 `codex`、`wavespeed`、本地 ComfyUI/Python 脚本；自动校验命令可用性、无 Shell 注入、支持 JSON/正则/目录快照三种产物发现）
  - `custom`：可插拔自定义 Python 适配器（支持 `run` / `check_status` / `wait_for_task`）
- **生产级计费防重与可恢复性**
  - `POST` 提交仅重试 `HTTP 429`，绝不对 `5xx`/超时自动重提交，避免双倍扣费
  - 提交后立即落盘 `~/.media-hub/history.jsonl`，支持 `history` / `status` / `wait` 断点恢复
  - 语义退出码：`0` 完成或已提交、`1` 错误、`2` 异步任务仍在运行（等待超时）
- **面向批量创作的工程体验**
  - `--prompt-file`（可重复拼接多个 `.md` / `.txt` 提示词文件），彻底避免多行/长 Prompt 的终端引号转义问题
  - `batch --manifest jobs.yaml --concurrency 3` 并发批量出图（支持全局风格拼接、启动错峰限频、单任务失败隔离与 `--dry-run` 整批预演）
  - `--ar` / `--aspect-ratio` 自动映射合法像素 `size`（如 `16:9` → `1536x1024`，可在 `providers.yaml` 中按厂商自定义 `aspect_ratio_sizes`）
- **零风险调试与智能路由**
  - `--dry-run --json` 预演完整请求（密钥自动脱敏、大段 base64 自动折叠），零费用验证新厂商配置
  - 支持 `--provider auto` 按任务能力（`t2i` / `i2i` / `t2v` / `i2v`）与优先级自动选择就绪通道
  - `-P / --param key=value` 透传任意厂商参数（支持 JSON 字面量与 `@./file.png` 本地文件编码）
- **密钥隔离与配置分层**
  - `.env` 与 `providers.yaml` 均支持 **Skill 内置 < `~/.media-hub/` 用户全局 < `<cwd>/.media-hub/` 项目级** 深度合并，升级 Skill 不覆盖个人配置，密钥永不入库
- **极简依赖**：仅需 Python 3.10+ 标准库与 `PyYAML`

---

## 快速开始

### 1. 克隆并安装依赖

```bash
git clone https://github.com/JY-Johnson/media-hub.git
cd media-hub
pip install -r requirements.txt
```

### 2. 初始化配置目录与密钥

一行命令安全初始化 `~/.media-hub/.env` 与 `~/.media-hub/providers.yaml`（不会覆盖已有文件）：

```bash
python scripts/media_cli.py init --json
```

编辑 `~/.media-hub/.env`，填入你需要启用的厂商 `BASE_URL` 和 `API_KEY`。

如需接入真实厂商（**OpenAI `gpt-image-1`、OpenRouter Gemini Image、硅基流动 Flux、火山方舟 Seedream、Fal.ai 异步视频**等），可直接从 [references/provider-templates.yaml](references/provider-templates.yaml) 复制配置到 `~/.media-hub/providers.yaml`。

### 3. 检查环境与无费预演

```bash
# 诊断当前配置层与缺失环境变量（绝不打印密钥值）
python scripts/media_cli.py doctor --json

# 列出已就绪通道
python scripts/media_cli.py list --ready --json

# 查看单个厂商详情
python scripts/media_cli.py show --provider openai_compat_image --json

# 零费用预演请求（自动脱敏 Header）
python scripts/media_cli.py generate --provider openai_compat_image --prompt "minimalist geometric logo" --dry-run --json
```

### 4. 生成图像与视频

```bash
# 文生图（自动路由或指定 --provider；--ar 自动映射合法 size）
python scripts/media_cli.py generate --prompt "cyberpunk street in rain, 35mm film" --ar 16:9 --json

# 从提示词文件拼接生成（适合长 Prompt / 风格复用）
python scripts/media_cli.py generate --prompt-file ./prompts/style.md --prompt-file ./prompts/01-cover.md --out ./outputs/cover.png --json

# 并发批量出图（从 JSON/YAML 清单一次生成整套配图/PPT/漫画）
python scripts/media_cli.py batch --manifest ./jobs.yaml --concurrency 3 --json

# 多图参考编辑 + 蒙版重绘
python scripts/media_cli.py generate --provider openai_compat_image \
  --prompt "place the product onto the wooden table" \
  --image ./product.png --image ./table.png --mask ./mask.png --json

# 首尾帧生视频 + 厂商扩展参数
python scripts/media_cli.py generate --provider vendor_async_video \
  --prompt "slow camera pan across misty mountains" \
  --first-frame ./start.png --duration 5 --aspect-ratio 16:9 -P seed=42 --json

# 查看最近异步任务历史 / 恢复等待
python scripts/media_cli.py history --limit 10 --json
python scripts/media_cli.py status --provider vendor_async_video --task-id <task_id> --json
python scripts/media_cli.py wait --provider vendor_async_video --task-id <task_id> --json
```

不同服务商可能返回相同的任务 ID。`history --task-id <task_id>` 会分别列出这些任务。遇到重号时，`status` 和 `wait` 需要显式传入 `--provider`，只恢复该服务商提交时使用的模型。已有的 JSONL 历史文件无需迁移。

---

## 作为 Agent Skill 挂载

本仓库遵循标准 `SKILL.md` 规范，直接复制或软链接到对应 Agent 的 Skills 目录即可自动发现：

- **Antigravity / Gemini**：`~/.gemini/config/skills/media-hub` 或 `<项目>/.agents/skills/media-hub`
- **Claude Code / Codex 等支持 `SKILL.md` 的 Agent**：放入对应项目的 `.claude/skills/media-hub` 或全局 skills 目录

详细协议字段与自定义适配器开发说明见 [references/custom-adapters.md](references/custom-adapters.md)。

---

## 项目结构

```text
media-hub/
├── SKILL.md                         # Agent Skill 规范与工作流指引
├── providers.yaml                   # 内置示例厂商注册表
├── .env.example                     # 环境变量模板
├── requirements.txt                 # 仅依赖 PyYAML
├── references/
│   ├── custom-adapters.md           # 协议字段、配置分层与自定义适配器文档
│   └── provider-templates.yaml      # 主流厂商开箱即用配置模板
├── scripts/
│   ├── media_cli.py                 # 统一 CLI 入口
│   ├── utils.py                     # 分层配置、安全 HTTP、模板渲染与媒体 I/O
│   └── adapters/
│       ├── openai_images.py         # /v1/images/* 适配器
│       ├── openai_chat.py           # /v1/chat/completions 出图适配器
│       ├── async_rest.py            # 通用声明式异步 REST 适配器
│       ├── cli_bridge.py            # 通用外部 CLI / OAuth 工具桥接适配器
│       └── custom/                  # 自定义 Python 插件目录
└── tests/
    └── test_media_hub.py            # 单元与 CLI 集成测试
```

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
