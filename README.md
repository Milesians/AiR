# AiR — AI Code Review Closure Runner

基于 [OpenCodeReview (`ocr`)](https://open-codereview.ai/) 的 CI/CD 代码审查闭环工具。

`AiR` 本身不直接调用 LLM，而是把代码审查内核委托给 `ocr` CLI，自身专注于企业级团队闭环：
- **GitLab MR 行内评论**：通过 Discussions / Notes API 将精确行级问题发布到 MR diff；
- **GitLab Issue 看板追踪**：按严重度阈值自动建单、指纹去重、指派责任人、`air::open` / `air::dismissed` 标签管理；
- **钉钉精准触达**：优先使用钉钉企业内部应用群互动卡片 + 通讯录 `org_email` 自动 `@责任人`，支持降级为自定义群机器人 Webhook；
- **零改造成本接入既有 GitLab CI**：自动兼容已配置的 `ANTHROPIC_*`、`OPENAI_*` 与 `OCR_LLM_*` 变量；本地宿主机已配置 `~/.opencodereview/config.json` 时可直接免配置复用。

---

## 快速接入 GitLab CI

### 第一步：配置 CI/CD 变量

已有 `ANTHROPIC_*` / `OPENAI_*` / `DINGTALK_*` / `GITLAB_TOKEN` 变量**无需改名**，AiR 自动兼容：

| 变量名 | 说明 | 示例 |
|--------|------|------|
| `ANTHROPIC_BASE_URL` | Anthropic 兼容 API 地址（自动映射给 `ocr`） | `https://api.example.com` |
| `ANTHROPIC_AUTH_TOKEN` | Anthropic 兼容 API Token | `sk-xxx` |
| `ANTHROPIC_MODEL` | 模型名称 | `claude-sonnet-4-6` |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | OpenAI 兼容模型配置（可选替代） | `https://api.example.com/v1` |
| `OCR_LLM_URL` / `OCR_LLM_API_KEY` / `OCR_LLM_MODEL` | 显式 OCR 模型配置（优先级最高） | — |
| `DINGTALK_WEBHOOK_URL` | 钉钉机器人 Webhook 地址（与企业应用群配置二选一） | `https://oapi.dingtalk.com/robot/send?access_token=xxx` |
| `DINGTALK_WEBHOOK_SECRET` | 钉钉机器人签名密钥（可选） | `SEC...` |
| `DINGTALK_CLIENT_ID` | 钉钉企业内部应用 ClientId（可选，用于群卡片与通讯录自动 `@人`） | `dingxxx` |
| `DINGTALK_CLIENT_SECRET` | 钉钉企业内部应用 ClientSecret（可选） | `xxx` |
| `DINGTALK_OPEN_CONVERSATION_ID` | 钉钉目标群聊 `openConversationId`（开启群卡片必填） | `cidxxx==` |
| `DINGTALK_CARD_TEMPLATE_ID` | 钉钉互动卡片模板 ID（可选；不填则走企业应用 Markdown 群消息） | `cb13c81f-...schema` |
| `GITLAB_TOKEN` | GitLab Access Token（MR 评论或 Issue 看板必填，需 `api` 权限） | `glpat-xxx` |

> `CI_COMMIT_SHA`、`CI_COMMIT_BEFORE_SHA`、`CI_MERGE_REQUEST_DIFF_BASE_SHA`、`CI_API_V4_URL`、`CI_PROJECT_ID`、`CI_PROJECT_URL`、`CI_MERGE_REQUEST_PROJECT_ID`、`CI_MERGE_REQUEST_IID` 由 GitLab 自动注入。`CI_JOB_TOKEN` 不具备写权限，不能替代 `GITLAB_TOKEN`。

---

### 第二步：在 `.gitlab-ci.yml` 中添加审查 Job

镜像已内置 `git >= 2.47`、`ocr` 单文件二进制与 `air` CLI，无需运行时下载：

```yaml
ai-code-review:
  stage: review
  image: ghcr.io/milesians/air/air:latest
  variables:
    AIR_WORK_DIR: $CI_PROJECT_DIR
    GIT_DEPTH: "0"
  script:
    - air
  rules:
    - if: $CI_PIPELINE_SOURCE == "push"
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  allow_failure: true
```

---

## 本地使用与调试

```bash
# 安装依赖（Python >= 3.13，本机需已安装 ocr）
uv sync

# 干跑审查单个 commit（仅打印中文摘要，不写 GitLab、不发钉钉）
uv run air --work-dir /path/to/repo --commit <SHA> --dry-run

# 干跑审查分支区间
uv run air --work-dir /path/to/repo --from main --to HEAD --dry-run

# 指定团队自定义 OCR 规则
uv run air --work-dir /path/to/repo --commit <SHA> --rule rules/custom.json --dry-run

# CI 模式（读取 CI_COMMIT_BEFORE_SHA / CI_COMMIT_SHA）
uv run air
```

---

## 工作原理

```text
GitLab Push / MR / 手动触发
    │
    ▼
air [--commit SHA | --from REF --to REF] [--rule PATH] [--dry-run]
    │
    ├─ 1. 解析 Git 提交范围与提交人信息（air/target.py）
    ├─ 2. 调用 `ocr review --format json`（air/ocr.py）
    │      ├─ 配置了 OCR_LLM_* / ANTHROPIC_* / OPENAI_* → 写入隔离临时 HOME 配置（默认中文）
    │      └─ 未配置模型环境变量 → 直接复用宿主机 ~/.opencodereview/config.json
    ├─ 3. 严重度映射与确定性门控（air/models.py）
    │      ├─ critical / high → blocker
    │      ├─ medium          → major
    │      └─ low / info      → minor
    │      默认 >= major 才触发建单与钉钉通知（过滤低优文档提示）
    └─ 4. 下游闭环输出（air/channels/）
           ├─ MR 模式：GitLab MR 行内 Discussions / 普通 Notes（不重复建 Issue）
           ├─ Push / Commit 模式：GitLab Commit 评论发布 OCR 原文 + GitLab Issue 建单去重
           └─ 钉钉企业应用群互动卡片（通讯录 org_email 自动 @责任人）/ Webhook 降级
```

---

## 项目结构

```text
air/
├── cli.py                 # CLI 入口与主流程编排
├── config.py              # 环境变量加载与 OCR 端点兼容映射
├── models.py              # 核心模型与 OCR 严重度映射
├── target.py              # Git 提交范围与变更文件解析
├── ocr.py                 # OpenCodeReview (ocr) CLI 适配器
├── contacts.py            # 提交人联系人解析
└── channels/
    ├── gitlab_mr.py       # GitLab MR 行内评论渠道
    ├── gitlab_issues.py   # GitLab Issue 建单与指纹去重渠道
    ├── dingtalk.py        # 钉钉推送门面（企业群卡片优先 + Webhook 兜底）
    └── dingtalk_app.py    # 钉钉企业内部应用 API 与通讯录 @人
rules/                     # 团队自定义 OCR 规则存放目录
docker/Dockerfile          # 极简 CI 镜像（python:3.13-slim-trixie + ocr + air）
tests/                     # 单元测试
```

---

## 环境变量完整参考

| 变量名 | 默认值 | 说明 |
|--------|--------|------|
| `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_MODEL` | — | 兼容原有 Anthropic 协议配置，自动映射给 `ocr` |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | — | 兼容原有 OpenAI 协议配置，自动映射给 `ocr` |
| `OCR_LLM_URL` / `OCR_LLM_API_KEY` / `OCR_LLM_MODEL` / `OCR_LLM_PROTOCOL` | — | 显式 OCR 模型配置（优先级最高，支持 `openai` / `anthropic`） |
| `AIR_OCR_BIN` | `ocr` | `ocr` 可执行文件路径 |
| `AIR_OCR_LANGUAGE` / `OCR_LANGUAGE` | `Chinese` | OCR 评论输出语言 |
| `AIR_OCR_RULE` | — | 自定义 OCR 规则 JSON 路径（`--rule` 优先） |
| `AIR_OCR_EFFORT` | — | 审核力度：`low` / `medium` / `high` |
| `AIR_OCR_TIMEOUT` | `0` | OCR 超时预算（分钟，`0` 表示不限制） |
| `AIR_OCR_MAX_TOKENS_BUDGET` | `0` | OCR 单次审查总 Token 预算上限（`0` 表示不限制） |
| `AIR_OCR_PROVIDER` / `AIR_OCR_MODEL` | — | 复用宿主机 `ocr` 配置时的临时覆盖 |
| `AIR_NOTIFY_MIN_SEVERITY` | `all` | 触发钉钉通知门槛：`all`（默认，每次都发不静默）/ `minor` / `major` / `blocker` |
| `AIR_ISSUE_MIN_SEVERITY` | `major` | 触发 GitLab Issue 建单的最低严重级别 |
| `GITLAB_TOKEN` | — | GitLab Access Token（需 `api` 权限） |
| `AIR_GITLAB_ISSUE_ENABLED` | 自动 | 检测到 `CI_API_V4_URL` + Token + 项目 ID 时自动开启 |
| `AIR_ISSUE_PROJECT_ID` / `AIR_ISSUE_TOKEN` | 复用当前项目 | 可选：将 Issue 集中落到独立看板仓库 |
| `DINGTALK_CLIENT_ID` / `DINGTALK_CLIENT_SECRET` / `DINGTALK_OPEN_CONVERSATION_ID` | — | 钉钉企业内部应用群通知与通讯录自动 `@人` |
| `DINGTALK_CARD_TEMPLATE_ID` / `DINGTALK_CARD_CONTENT_KEY` / `DINGTALK_CARD_STREAMING` | `content` / `true` | 钉钉互动卡片模板参数 |
| `DINGTALK_DEPT_IDS` / `DINGTALK_FALLBACK_USER_IDS` | — | 通讯录部门范围与兜底 `@` 人员 |
| `DINGTALK_WEBHOOK_URL` / `DINGTALK_WEBHOOK_SECRET` | — | 钉钉自定义群机器人 Webhook 与加签密钥 |
| `AIR_CONTACTS` | — | 可选联系人 JSON，用于兜底 `@mention` 与 GitLab Issue 指派 |
| `AIR_PROJECT_NAME` | 自动 | 钉钉展示项目名（优先 `CI_PROJECT_PATH` / `CI_PROJECT_NAME` / 目录名） |
| `AIR_WORK_DIR` | — | 代码仓库路径（`--work-dir` 优先） |
