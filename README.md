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
| `gerrit-reviewer serve` | 启动 dispatcher（事件源、调度、在 Aegra 上运行审查） |
| `gerrit-reviewer trigger <change>` | 让运行中的 dispatcher 考虑某个 change（供 CI 调用） |
| `gerrit-reviewer eval <目录>` | 离线评估一组标注过的快照 |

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
- 仓库搜索工具（`search_code`、`list_files`）需在设置中开启 `[mirror] enabled = true`：每个项目一个本地裸镜像，只浅拉被审 change 的 ref。
- 审查指南：仓库目标分支上的 `REVIEW_GUIDELINES.md`（路径可在 `policy.guideline_files` 配置）会加入提示词。只读目标分支，避免 change 自己改写 bot 的指令。

## 上线与运维

- 先把 `policy.projects` 设为一个沙箱项目，确认评论和投票符合预期后再扩大范围。
- Dispatcher 只运行一个实例：同一 change 同时只跑一个审查依赖于此。
- 能访问 Aegra 的人可以以 bot 身份发起审查并消耗 LLM 额度。`policy.projects`、opt-out 标签、私有 change 和每日预算对 `force` 同样生效；`snapshot_input` 回放不访问 Gerrit，也不发布。
- 超过 `budget.max_files`、`max_changed_lines` 或 `max_total_bytes` 的 change 只收到一条提示；新旧版本任一超过 `max_file_bytes` 的文件只列出路径。
- 审查出错或超过 `dispatcher.run_timeout_s`（超时的 run 会被取消）时，按 `retry_backoff_s` 指数退避重试 `max_retries` 次，之后等 change 有新动态。`GET /healthz` 给出排队和运行数、各结果计数、放弃次数，以及轮询的最近成功时间和连续失败次数。
- 被审代码可能通过提示注入影响模型输出。bot 能做的只有在该 change 上评论、回复、解决讨论串和按 `policy` 投票（默认 `Code-Review` ±1），因此不要让 bot 的赞成票满足提交条件。
- 非 UTF-8 文件按替换字符解码。目前只在 Gerrit 3.14.3 上验证过。

## 评估

用标注过的快照离线比较模型和提示词版本。真实模型会消耗 token，代码也会发给该端点。

```bash
gerrit-reviewer fetch 12345                                  # 只读导出快照
gerrit-reviewer eval-case .snapshots/12345.json --name null-check --split eval
# 编辑 eval/null-check.json 的 "expect"：findings（path 与行范围）、thread_states、vote
gerrit-reviewer eval eval/ --split eval --model model-a --prompt-version v1
```

只在 `eval` 集上调提示词；`test` 集留作不参与调优的度量。相似的变更放在同一个集合里。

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

本地验收环境：私有 Gerrit（开发登录模式）、示例项目、Aegra 和 dispatcher（四种事件源全开），默认用规则化的演示模型，也可以换成真实模型。启动后的使用说明在 `.cache/acceptance/ACCEPTANCE.md`：

```bash
.venv/bin/python -m tests.acceptance start    # 另有 status、stop（保留数据）、down（全部删除）
```

Aegra 端到端测试另需一个装有 `aegra-cli`、`pgserver` 和本项目的 venv（默认 `.cache/aegra-venv`，可用 `AEGRA_VENV` 指定）；缺少时自动跳过：

```bash
python3 -m venv .cache/aegra-venv
.cache/aegra-venv/bin/pip install aegra-cli pgserver -e ".[dispatcher]"
```
