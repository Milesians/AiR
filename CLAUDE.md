# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

# AiR - AI Code Review Closure Runner

基于 [OpenCodeReview (`ocr`)](https://github.com/alibaba/open-code-review) 的 CI/CD 无状态代码审查闭环工具。AiR 本身不内嵌 LLM SDK，通过子进程调用 `ocr review --format json` 完成代码分析，自身专注处理 Git 范围解析、严重度阈值门控、GitLab MR 行内评论、GitLab Issue 建单去重与钉钉精准通知。

## 开发命令

```bash
# 安装依赖（Python >= 3.13）
uv sync

# 干跑测试单个 commit（不写 GitLab、不发钉钉）
uv run air --work-dir /path/to/repo --commit <SHA> --dry-run --debug

# 区间审查
uv run air --work-dir /path/to/repo --from main --to HEAD --dry-run

# CI 模式（读取 CI_COMMIT_BEFORE_SHA / CI_COMMIT_SHA）
uv run air

# 运行单元测试与类型检查
uv run python -m unittest discover -s tests -v
uvx pyright
```

## 项目架构

扁平分层：顶层 `air/` 承载编排、配置、模型与 OCR 适配；所有外部闭环通道收拢在 `air/channels/`；团队自定义 OCR 规则放在 `rules/`。

### 执行流程（入口：`air.cli:main`）

1. `air/cli.py:main()` 解析 `--commit` / `--from` / `--to` / `--rule` / `--work-dir` / `--dry-run`，构建 `ReviewTarget` 和 `AppConfig`。
2. `air/ocr.py:OcrReviewer.review(target)` 调用外部 `ocr review --format json --output <tmp> --audience agent`：
   - 若环境配置了 `OCR_LLM_*`、`ANTHROPIC_*` 或 `OPENAI_*`，写入隔离临时 `$HOME/.opencodereview/config.json`（`0600`），不污染宿主机配置；
   - 若未配置模型环境变量，直接复用宿主机 `~/.opencodereview/config.json`；
   - 始终注入 `GIT_CONFIG_COUNT=1` / `safe.directory=*` 避免 CI 容器权限报错。
3. `parse_ocr_payload()` 将 OCR 4 级严重度映射为 AiR 3 级（`critical`/`high` → `blocker`、`medium` → `major`、`low`/`info` → `minor`），按 `AIR_NOTIFY_MIN_SEVERITY`（默认 `all`，全量发送不静默）计算 `should_notify`，并生成中文 Markdown 摘要 `body` 与完整 OCR 原文 `raw_report`。
4. 若开启 `--dry-run`，打印摘要后直接返回；否则按模式执行闭环通道：
   - MR 模式（存在 `CI_MERGE_REQUEST_IID`）：调用 `air/channels/gitlab_mr.py:GitLabChannel.send()` 通过 Discussions / Notes API 发布行内或普通评论，跳过 GitLab Issue 看板；
   - 非 MR 模式（Push / 手动 `--commit` / `--from --to`）：先调用 `GitLabChannel.send_commit_comment()` 将完整 OCR 原文发布到目标 commit 评论（`POST /repository/commits/:sha/comments`），再调用 `air/channels/gitlab_issues.py:GitLabIssueChannel.sync()` 按 `AIR_ISSUE_MIN_SEVERITY`（默认 `major`）建单、指纹去重、过滤 `air::dismissed` 并指派提交人；
   - `air/channels/dingtalk.py:DingtalkChannel.send()`：达到 `should_notify` 时，优先走企业内部应用群互动卡片（通讯录 `org_email` 自动 `@责任人`）并在非 MR 模式下将 `outTrackId` 写回新建 Issue 元数据，失败或未配置时降级自定义 Webhook。

### 模块一览

| 模块 | 职责 |
|------|------|
| `air/cli.py` | `air` 命令入口与同步主流程编排 |
| `air/config.py` | `AppConfig`，加载环境变量并向后兼容 `ANTHROPIC_*` / `OPENAI_*` / `OCR_LLM_*` |
| `air/models.py` | `ReviewSeverity`、`map_ocr_severity`、`ReviewLine`、`ReviewComment`、`ResolvedIssue`、`ReviewResult` |
| `air/target.py` | `CommitInfo`、`ReviewTarget` 及 Git commit / range 解析 |
| `air/ocr.py` | `OcrReviewer` 与 `parse_ocr_payload`，封装 `ocr` CLI 调用、隔离配置和结果转换 |
| `air/contacts.py` | 联系人解析与提交人匹配 |
| `air/channels/gitlab_mr.py` | `GitLabChannel`，MR 行内 Discussions/Notes 推送与降级 |
| `air/channels/gitlab_issues.py` | `GitLabIssueChannel`，Issue 看板建单、指纹去重与卡片追踪 ID 回写 |
| `air/channels/dingtalk.py` | `DingtalkChannel`，优先企业应用群卡片、降级自定义 Webhook |
| `air/channels/dingtalk_app.py` | `DingtalkAppClient`，钉钉企业通讯录查人（`org_email`/部门/搜索）与互动卡片投放 |
| `rules/` | 托管团队自定义 OCR 规则 JSON |
| `docker/Dockerfile` | 极简 CI 镜像（`python:3.13-slim-trixie` + 单文件 `ocr` 二进制 + `air`） |

## 关键约定

- 纯同步架构（无 `asyncio`、`claude-agent-sdk` 依赖），仅依赖 `pydantic`、`requests`、`python-dotenv` 与外部 `ocr` 二进制。
- 严格保留原有 GitLab CI Variables 名称（`ANTHROPIC_*`、`OPENAI_*`、`GITLAB_TOKEN`、`DINGTALK_*`、`AIR_*`），确保存量流水线零改造平滑切换。
- 新增外部闭环通道放在 `air/channels/`；团队规则放在 `rules/`。
- CI/CD 通过 `.github/workflows/release.yml` 在推送 Git Tag 时构建并发布 `ghcr.io/milesians/air/air:<tag>` 与 `latest`。
