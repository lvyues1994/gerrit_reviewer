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

## 开发

```bash
.venv/bin/python -m pytest          # 单元测试
.venv/bin/ruff check src tests
.venv/bin/pyright
```
