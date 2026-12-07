from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import shutil
from typing import Literal, cast

from air.models import ReviewSeverity

logger = logging.getLogger(__name__)

NotifyLevel = Literal["all", "minor", "major", "blocker"]

_TRUE_VALUES = {"1", "true", "yes", "y", "on"}
_FALSE_VALUES = {"0", "false", "no", "n", "off"}
_VALID_SEVERITIES = {"blocker", "major", "minor"}
_VALID_NOTIFY_LEVELS = {"all", "minor", "major", "blocker"}


def _mask(value: str, show: int = 4) -> str:
    """遮盖敏感值，显示前后若干字符"""
    if not value:
        return "(未设置)"
    if len(value) <= show * 2:
        return "***"
    return f"{value[:show]}***{value[-show:]}"


def _env_bool(key: str, default: bool) -> bool:
    """从环境变量解析布尔值"""
    raw = os.getenv(key, "").strip()
    if not raw:
        return default

    value = raw.lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False

    logger.warning("环境变量 %s=%s 不是有效布尔值，使用默认值 %s", key, raw, default)
    return default


def _env_url(key: str) -> str:
    """读取 URL 环境变量，并容错清理常见 .env 误写"""
    value = os.getenv(key, "").strip()
    if not value:
        return ""

    for _ in range(2):
        value = value.strip().strip(",").strip().strip("\"'")
    return value.rstrip("/")


def _env_csv(key: str) -> list[str]:
    """从环境变量解析逗号分隔的字符串列表"""
    raw = os.getenv(key, "").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_csv_with_default(key: str, default: list[str]) -> list[str]:
    """从环境变量解析逗号分隔的小写列表；未设置时返回默认值，显式清空或关闭时返回空列表"""
    raw_env = os.getenv(key)
    if raw_env is None:
        return list(default)
    raw = raw_env.strip()
    if not raw or raw.lower() in {"none", "off", "false"}:
        return []
    return [item.strip().lower() for item in raw.split(",") if item.strip()]


def _env_severity(key: str, default: ReviewSeverity = "major") -> ReviewSeverity:
    """从环境变量解析严重级别阈值"""
    raw = os.getenv(key, "").strip().lower()
    if not raw:
        return default
    if raw in _VALID_SEVERITIES:
        return cast(ReviewSeverity, raw)
    logger.warning("环境变量 %s=%s 不是有效严重级别，使用默认值 %s", key, raw, default)
    return default


def _env_notify_level(key: str, default: NotifyLevel = "all") -> NotifyLevel:
    """从环境变量解析钉钉通知门槛（all 表示每次审查都发送，不静默）"""
    raw = os.getenv(key, "").strip().lower()
    if not raw:
        return default
    if raw in _VALID_NOTIFY_LEVELS:
        return cast(NotifyLevel, raw)
    logger.warning("环境变量 %s=%s 不是有效通知级别，使用默认值 %s", key, raw, default)
    return default


def _env_non_negative_int(key: str, default: int) -> int:
    """从环境变量解析非负整数"""
    raw = os.getenv(key, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("环境变量 %s=%s 不是有效整数，使用默认值 %d", key, raw, default)
        return default


def _resolve_project_name(work_dir: str | None) -> str:
    """解析项目名称：AIR_PROJECT_NAME > CI_PROJECT_PATH > CI_PROJECT_NAME > 目录名"""
    for key in ("AIR_PROJECT_NAME", "CI_PROJECT_PATH", "CI_PROJECT_NAME"):
        if value := os.getenv(key, "").strip():
            return value

    if work_dir:
        return Path(work_dir).resolve().name

    return "未知项目"


def _resolve_ocr_bin() -> str:
    """解析 ocr 可执行文件路径：AIR_OCR_BIN > PATH 查找 > ocr"""
    if path := os.getenv("AIR_OCR_BIN", "").strip():
        return path
    return shutil.which("ocr") or "ocr"


def _resolve_ocr_llm() -> tuple[str, str, str, str]:
    """解析 OCR 模型端点配置：(url, api_key, model, protocol)

    向后兼容现有 GitLab CI 变量：
    1. 显式 OCR_LLM_* 变量优先
    2. 兼容原 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN(或 API_KEY) / ANTHROPIC_MODEL
    3. 兼容原 OPENAI_BASE_URL / OPENAI_API_KEY / OPENAI_MODEL
    4. 均未设置时返回空元组，由 ocr 复用宿主机 ~/.opencodereview/config.json
    """
    ocr_url = _env_url("OCR_LLM_URL")
    ocr_key = (
        os.getenv("OCR_LLM_API_KEY", "").strip()
        or os.getenv("OCR_LLM_TOKEN", "").strip()
        or os.getenv("OCR_LLM_AUTH_TOKEN", "").strip()
    )
    ocr_model = os.getenv("OCR_LLM_MODEL", "").strip()
    ocr_protocol = os.getenv("OCR_LLM_PROTOCOL", "").strip().lower()
    if ocr_url or ocr_key or ocr_model:
        if not ocr_protocol:
            ocr_protocol = "anthropic" if _env_bool("OCR_USE_ANTHROPIC", False) else "openai"
        return ocr_url, ocr_key, ocr_model, ocr_protocol

    ant_url = _env_url("ANTHROPIC_BASE_URL")
    ant_key = (
        os.getenv("ANTHROPIC_AUTH_TOKEN", "").strip()
        or os.getenv("ANTHROPIC_API_KEY", "").strip()
    )
    ant_model = os.getenv("ANTHROPIC_MODEL", "").strip()
    if ant_url or ant_key or ant_model:
        return ant_url, ant_key, ant_model, "anthropic"

    oai_url = _env_url("OPENAI_BASE_URL")
    oai_key = os.getenv("OPENAI_API_KEY", "").strip()
    oai_model = os.getenv("OPENAI_MODEL", "").strip()
    if oai_url or oai_key or oai_model:
        return oai_url, oai_key, oai_model, "openai"

    return "", "", "", ""


def _resolve_gitlab_issue_enabled() -> bool:
    """解析是否启用 GitLab Issue 看板闭环"""
    if os.getenv("AIR_GITLAB_ISSUE_ENABLED", "").strip():
        return _env_bool("AIR_GITLAB_ISSUE_ENABLED", False)

    has_api_url = bool(_env_url("CI_API_V4_URL"))
    has_token = bool(os.getenv("AIR_ISSUE_TOKEN", "").strip() or os.getenv("GITLAB_TOKEN", "").strip())
    has_project = bool(
        os.getenv("AIR_ISSUE_PROJECT_ID", "").strip()
        or os.getenv("CI_MERGE_REQUEST_PROJECT_ID", "").strip()
        or os.getenv("CI_PROJECT_ID", "").strip()
    )
    return has_api_url and has_token and has_project


@dataclass
class AppConfig:
    """统一应用配置，从环境变量加载"""

    # 工作目录（代码仓库路径，命令行 > 环境变量）
    work_dir: str | None = field(default=None)

    # OpenCodeReview (ocr) 引擎配置
    ocr_bin: str = field(default_factory=_resolve_ocr_bin)
    ocr_language: str = field(
        default_factory=lambda: (
            os.getenv("AIR_OCR_LANGUAGE", "").strip()
            or os.getenv("OCR_LANGUAGE", "").strip()
            or "Chinese"
        )
    )
    ocr_rule_path: str = field(default_factory=lambda: os.getenv("AIR_OCR_RULE", "").strip())
    ocr_effort: str = field(default_factory=lambda: os.getenv("AIR_OCR_EFFORT", "").strip())
    ocr_provider: str = field(default_factory=lambda: os.getenv("AIR_OCR_PROVIDER", "").strip())
    ocr_model: str = field(default_factory=lambda: os.getenv("AIR_OCR_MODEL", "").strip())
    ocr_timeout_minutes: int = field(
        default_factory=lambda: _env_non_negative_int("AIR_OCR_TIMEOUT", 0)
    )
    ocr_max_tokens_budget: int = field(
        default_factory=lambda: _env_non_negative_int("AIR_OCR_MAX_TOKENS_BUDGET", 0)
    )

    # 从环境变量映射的临时 OCR 端点（兼容现有 ANTHROPIC_* / OPENAI_* / OCR_LLM_*）
    ocr_llm_url: str = field(default="")
    ocr_llm_api_key: str = field(default="")
    ocr_llm_model: str = field(default="")
    ocr_llm_protocol: str = field(default="")

    # 钉钉通知门槛（默认 all：每次审查都发送，不静默；可设为 minor/major/blocker 按级别过滤）
    notify_min_severity: NotifyLevel = field(
        default_factory=lambda: _env_notify_level("AIR_NOTIFY_MIN_SEVERITY", "all")
    )

    # GitLab MR 评论
    gitlab_api_url: str = field(default_factory=lambda: _env_url("CI_API_V4_URL"))
    gitlab_token: str = field(default_factory=lambda: os.getenv("GITLAB_TOKEN", ""))
    gitlab_project_id: str = field(
        default_factory=lambda: (
            os.getenv("CI_MERGE_REQUEST_PROJECT_ID", "").strip()
            or os.getenv("CI_PROJECT_ID", "").strip()
        )
    )
    gitlab_merge_request_iid: str = field(
        default_factory=lambda: os.getenv("CI_MERGE_REQUEST_IID", "").strip()
    )
    gitlab_pipeline_id: str = field(
        default_factory=lambda: os.getenv("CI_PIPELINE_ID", "").strip()
    )
    gitlab_job_name: str = field(
        default_factory=lambda: os.getenv("CI_JOB_NAME", "").strip()
    )

    # MR 轮次控制与噪音过滤
    mr_incremental_after_rounds: int = field(
        default_factory=lambda: _env_non_negative_int("AIR_MR_INCREMENTAL_AFTER_ROUNDS", 3)
    )
    mr_default_rule_enabled: bool = field(
        default_factory=lambda: _env_bool("AIR_MR_DEFAULT_RULE", True)
    )
    mr_ignore_minor_categories: list[str] = field(
        default_factory=lambda: _env_csv_with_default("AIR_MR_IGNORE_MINOR_CATEGORIES", ["style"])
    )

    # GitLab Issue 看板闭环
    gitlab_issue_enabled: bool = field(default_factory=_resolve_gitlab_issue_enabled)
    gitlab_issue_project_id: str = field(
        default_factory=lambda: os.getenv("AIR_ISSUE_PROJECT_ID", "").strip()
    )
    gitlab_issue_token: str = field(
        default_factory=lambda: os.getenv("AIR_ISSUE_TOKEN", "")
    )
    gitlab_project_url: str = field(default_factory=lambda: _env_url("CI_PROJECT_URL"))
    gitlab_commit_branch: str = field(
        default_factory=lambda: (
            os.getenv("CI_MERGE_REQUEST_SOURCE_BRANCH_NAME", "").strip()
            or os.getenv("CI_COMMIT_BRANCH", "").strip()
            or os.getenv("CI_COMMIT_REF_NAME", "").strip()
        )
    )
    gitlab_issue_min_severity: ReviewSeverity = field(
        default_factory=lambda: _env_severity("AIR_ISSUE_MIN_SEVERITY", "major")
    )

    # 钉钉群机器人 Webhook
    dingtalk_webhook_url: str = field(
        default_factory=lambda: os.getenv("DINGTALK_WEBHOOK_URL", "")
    )
    dingtalk_webhook_secret: str = field(
        default_factory=lambda: os.getenv("DINGTALK_WEBHOOK_SECRET", "")
    )

    # 钉钉企业内部应用（群互动卡片 + 通讯录自动 @人）
    dingtalk_client_id: str = field(
        default_factory=lambda: os.getenv("DINGTALK_CLIENT_ID", "").strip()
    )
    dingtalk_client_secret: str = field(
        default_factory=lambda: os.getenv("DINGTALK_CLIENT_SECRET", "").strip()
    )
    dingtalk_robot_code: str = field(
        default_factory=lambda: os.getenv("DINGTALK_ROBOT_CODE", "").strip()
    )
    dingtalk_open_conversation_id: str = field(
        default_factory=lambda: os.getenv("DINGTALK_OPEN_CONVERSATION_ID", "").strip()
    )
    dingtalk_card_template_id: str = field(
        default_factory=lambda: os.getenv("DINGTALK_CARD_TEMPLATE_ID", "").strip()
    )
    dingtalk_card_content_key: str = field(
        default_factory=lambda: os.getenv("DINGTALK_CARD_CONTENT_KEY", "content").strip() or "content"
    )
    dingtalk_card_streaming: bool = field(
        default_factory=lambda: _env_bool("DINGTALK_CARD_STREAMING", True)
    )
    dingtalk_dept_ids: list[str] = field(
        default_factory=lambda: _env_csv("DINGTALK_DEPT_IDS")
    )
    dingtalk_fallback_user_ids: list[str] = field(
        default_factory=lambda: _env_csv("DINGTALK_FALLBACK_USER_IDS")
    )

    # 联系人与项目名
    contacts_json: str = field(default_factory=lambda: os.getenv("AIR_CONTACTS", ""))
    project_name: str = field(default="")

    def __post_init__(self) -> None:
        if self.work_dir is None:
            self.work_dir = os.getenv("AIR_WORK_DIR")
        if not self.project_name:
            self.project_name = _resolve_project_name(self.work_dir)
        if not self.gitlab_issue_project_id:
            self.gitlab_issue_project_id = self.gitlab_project_id
        if not self.gitlab_issue_token:
            self.gitlab_issue_token = self.gitlab_token
        if not self.dingtalk_robot_code:
            self.dingtalk_robot_code = self.dingtalk_client_id

        if not (self.ocr_llm_url or self.ocr_llm_api_key or self.ocr_llm_model):
            url, key, model, protocol = _resolve_ocr_llm()
            self.ocr_llm_url = url
            self.ocr_llm_api_key = key
            self.ocr_llm_model = model
            self.ocr_llm_protocol = protocol

        logger.info(
            "配置加载完成：work_dir=%s, project_name=%s, notify_min_severity=%s",
            self.work_dir or "(未设置)",
            self.project_name,
            self.notify_min_severity,
        )
        logger.info(
            "OCR 配置：bin=%s, language=%s, env_llm=%s (protocol=%s, url=%s, model=%s, key=%s), rule=%s",
            self.ocr_bin,
            self.ocr_language,
            self.ocr_env_llm_configured,
            self.ocr_llm_protocol or "(复用宿主机配置)",
            self.ocr_llm_url or "(未设置)",
            self.ocr_model or self.ocr_llm_model or "(复用宿主机配置)",
            _mask(self.ocr_llm_api_key),
            self.ocr_rule_path or "(默认内置规则)",
        )
        logger.info(
            "GitLab 配置：api_url=%s, project_id=%s, merge_request_iid=%s, token=%s",
            self.gitlab_api_url or "(未设置)",
            self.gitlab_project_id or "(未设置)",
            self.gitlab_merge_request_iid or "(非 MR)",
            _mask(self.gitlab_token),
        )
        logger.info(
            "MR 轮次策略：incremental_after_rounds=%d, default_rule=%s, ignore_minor_categories=%s",
            self.mr_incremental_after_rounds,
            self.mr_default_rule_enabled,
            self.mr_ignore_minor_categories or "(无)",
        )
        logger.info(
            "GitLab Issue 配置：enabled=%s, issue_project_id=%s, min_severity=%s, token=%s",
            self.gitlab_issue_enabled,
            self.gitlab_issue_project_id or "(未设置)",
            self.gitlab_issue_min_severity,
            _mask(self.gitlab_issue_token),
        )
        logger.info(
            "钉钉配置：webhook=%s, secret=%s, app_client_id=%s, app_secret=%s, open_conversation_id=%s, card_template=%s",
            _mask(self.dingtalk_webhook_url),
            _mask(self.dingtalk_webhook_secret),
            _mask(self.dingtalk_client_id),
            _mask(self.dingtalk_client_secret),
            _mask(self.dingtalk_open_conversation_id),
            self.dingtalk_card_template_id or "(未设置)",
        )

    @property
    def ocr_env_llm_configured(self) -> bool:
        """是否通过环境变量配置了 OCR LLM 端点（CI 模式免交互配置）"""
        return bool(self.ocr_llm_url or self.ocr_llm_api_key or self.ocr_llm_model)

    @property
    def dingtalk_app_configured(self) -> bool:
        """钉钉企业内部应用凭据是否已配置"""
        return bool(self.dingtalk_client_id and self.dingtalk_client_secret)

    @property
    def dingtalk_app_group_configured(self) -> bool:
        """钉钉企业内部应用群通知是否已配置"""
        return self.dingtalk_app_configured and bool(self.dingtalk_open_conversation_id)

    @property
    def gitlab_mr_configured(self) -> bool:
        """GitLab MR 读写闭环是否具备完整配置"""
        return bool(
            self.gitlab_merge_request_iid
            and self.gitlab_api_url
            and self.gitlab_token
            and self.gitlab_project_id
        )

    @property
    def gitlab_issue_configured(self) -> bool:
        """GitLab Issue 看板闭环是否具备实际运行所需配置"""
        return (
            self.gitlab_issue_enabled
            and bool(self.gitlab_api_url)
            and bool(self.gitlab_issue_token)
            and bool(self.gitlab_issue_project_id)
        )
