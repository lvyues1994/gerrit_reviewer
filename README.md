# gerrit_reviewer

面向 Gerrit 的可互动 AI 代码审查者，做法来自 purecpp 2026 演讲《具有互动能力的 Agentic 代码审查》：

- 给模型看自带行号的 diff，新评注只能落在显示了行号的行上；行号、范围和发布由代码负责。
- 只开放只读工具（`read_file`），不开放 shell。
- 再次审查时每轮重新渲染 Transitional Diff：`Hunk` / `Hunk (superseded)` / `Hunk (new)` 加讨论串，模型可以回复、解决或重开自己的讨论串；投票随讨论串状态走。

## 安装

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev,dispatcher]"
```

## 配置

设置可以写在 TOML 文件里（`--config` 或 `$GERRIT_REVIEWER_CONFIG`），环境变量 `GERRIT_REVIEWER_<段>__<键>` 会覆盖文件。密钥只放环境变量。

```toml
[gerrit]
url = "https://gerrit.example.com"
username = "ai-reviewer"

[llm]
base_url = "https://llm-gateway.example.com/v1"   # 任意 OpenAI 兼容端点，需支持 tool calling
model = "your-model"

[policy]
label = "Code-Review"   # 设为空即不投票
language = "中文"
projects = ["platform/*"]
```

```bash
export GERRIT_REVIEWER_GERRIT__HTTP_PASSWORD=...
export GERRIT_REVIEWER_LLM__API_KEY=...
```

bot 账号应加入 Gerrit 的 `Service Users` 组。

## 命令

| 命令 | 作用 |
|---|---|
| `gerrit-reviewer fetch <change>` | 只读导出快照到 `.snapshots/` |
| `gerrit-reviewer render <快照>` | 打印模型将看到的文本 |
| `gerrit-reviewer review <change>` | 审查并打印计划发出的 Gerrit 请求（不发布） |
| `gerrit-reviewer review <change> --publish` | 审查并发布 |
| `gerrit-reviewer replay <快照或运行记录> --model <m>` | 离线换模型或提示词重跑同一输入 |

快照和运行记录（`.snapshots/`、`.runs/`）含被审代码，已被 git 忽略。

## 部署

| 组件 | 说明 |
|---|---|
| Aegra | 运行审查图（`aegra.json` 中的 `gerrit_review`），每个 change 一个 thread，审查账本存在 thread 状态里。需要 PostgreSQL，Redis 可选。环境变量模板见 `deploy/aegra.env.example`。 |
| Dispatcher | `gerrit-reviewer serve`：接收 stream-events、webhooks 和 CI 触发，加上 REST 对账轮询；按 change 防抖，同一 change 同时只跑一个审查，然后在 Aegra 上创建 run。 |
| Langfuse | 可选。Aegra 通过 OpenTelemetry 导出（`OTEL_TARGETS=LANGFUSE`）；trace 中含被审代码，需控制访问权限。 |

设置模板见 `deploy/gerrit-reviewer.example.toml`。

- Aegra 的 `AUTH_TYPE=noop` 没有鉴权，只应监听 127.0.0.1 或内网。
- 评论里的一键应用建议（`fix_suggestions`）需要管理员在 `gerrit.config` 中开启实验特性 `GerritBackendFeature__allow_fix_suggestions_in_comments`（截至 3.15 默认关闭），之后在设置中写 `capability_overrides = { fix_suggestions = true }`。未开启时建议以代码块形式写进评论正文。
- 换模型或提示词：在 Aegra 中为 `gerrit_review` 建 assistant 版本，`configurable` 可设 `model`、`prompt_version`、`language`。

## 开发

```bash
.venv/bin/python -m pytest          # 单元测试
.venv/bin/ruff check src tests
.venv/bin/pyright
```

集成测试会在本机起一个私有 Gerrit（3.14.3，需 Java 21，监听 127.0.0.1，结束后清理）：

```bash
.venv/bin/python -m pytest -m integration tests/integration
```

Aegra 端到端测试另需一个装有 `aegra-cli`、`pgserver` 和本项目的 venv（默认 `.cache/aegra-venv`，可用 `AEGRA_VENV` 指定）；缺少时自动跳过：

```bash
python3 -m venv .cache/aegra-venv
.cache/aegra-venv/bin/pip install aegra-cli pgserver -e ".[dispatcher]"
```
