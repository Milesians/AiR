from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
import hashlib
import json
import logging
import re
from typing import Any, Literal

from air.config import NotifyLevel
from air.models import ReviewComment, ReviewResult
from air.ocr import rebuild_review_result
from air.target import (
    ReviewTarget,
    _git_commit_exists,
    _git_diff_has_changes,
    _git_is_ancestor,
)

logger = logging.getLogger(__name__)

_META_RE = re.compile(r"<!--\s*air:meta\s+(\{.*?\})\s*-->", re.DOTALL)
_LEGACY_AI_NOTICE_MARKER = "本评论由 **AiR** 自动生成并发布"
_FALLBACK_NOTICE_MARKER = "GitLab 行内定位失败，已降级为普通评论"
_OCR_BACKGROUND_TAG_RE = re.compile(r"</?ocr[-_](?:user[-_])?background>", re.IGNORECASE)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DISMISS_KEYWORDS = (
    "误报",
    "故意",
    "刻意",
    "预期",
    "设计如此",
    "无所谓",
    "忽略",
    "不需要修改",
    "不用改",
    "暂不处理",
    "false positive",
    "intentional",
    "wontfix",
    "won't fix",
    "by design",
    "ignore",
)
_IGNORED_PIPELINE_STATUSES = {
    "canceled",
    "skipped",
    "manual",
    "created",
    "waiting_for_resource",
    "preparing",
    "scheduled",
}
_ACTIVE_PIPELINE_STATUSES = {"running", "pending"}


def _normalize_path(path: str | None) -> str:
    return (path or "").strip().lstrip("./").lower()


def _normalize_text(text: str) -> str:
    return re.sub(r"[\s`*_#\-.,:;!?()\[\]{}，。！？；：、（）【】]+", "", text).lower()


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return None


def _truncate(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    return f"{text[: max_len - 1].rstrip()}…"


def compute_finding_fingerprint(path: str | None, title_or_body: str) -> str:
    """基于文件路径与问题文本计算稳定指纹（12 位 hex）"""
    norm_path = _normalize_path(path)
    norm_text = _normalize_text(title_or_body)
    digest = hashlib.sha1(f"{norm_path}\n{norm_text}".encode("utf-8")).hexdigest()
    return digest[:12]


def format_mr_meta(payload: dict[str, Any]) -> str:
    """将结构化元数据序列化为隐藏 HTML 注释"""
    serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"<!-- air:meta {serialized} -->"


def parse_mr_meta(body: str) -> dict[str, Any]:
    """从评论正文中解析最后一个有效的 <!-- air:meta ... --> JSON 对象"""
    matches = _META_RE.findall(body)
    for raw in reversed(matches):
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


@dataclass(frozen=True)
class MrRunRecord:
    """从 MR 历史评论或流水线中提取的单次 AiR 运行记录"""

    round_number: int = 0
    head_sha: str = ""
    base_sha: str = ""
    pipeline_id: str = ""
    created_at: str = ""


@dataclass(frozen=True)
class HistoricalMrComment:
    """MR 历史上已发布的一条 AiR 评论及作者反馈"""

    discussion_id: str
    note_id: int | None
    fingerprint: str
    file_path: str
    line: int | None
    severity: str
    category: str
    title: str
    body_excerpt: str
    resolvable: bool
    resolved: bool
    round_number: int
    head_sha: str
    base_sha: str
    pipeline_id: str
    created_at: str
    author_replies: tuple[str, ...] = ()
    author_dismissed: bool = False


@dataclass
class MrReviewContext:
    """MR 多轮审查状态、增量区间及过滤统计上下文"""

    round_number: int = 1
    incremental_after_rounds: int = 3
    review_mode: Literal["full", "incremental", "skip_no_changes"] = "full"
    fallback_reason: str = ""
    last_reviewed_sha: str = ""
    current_base_sha: str = ""
    mr_title: str = ""
    mr_description: str = ""
    historical_comments: list[HistoricalMrComment] = field(default_factory=list)
    unresolved_comments: list[HistoricalMrComment] = field(default_factory=list)
    effective_target: ReviewTarget = field(default_factory=ReviewTarget)
    filtered_duplicate_count: int = 0
    filtered_noise_count: int = 0

    @property
    def is_over_round_limit(self) -> bool:
        """当前是否已超过允许全量复审的轮次阈值（默认 > 3 轮）"""
        return self.incremental_after_rounds > 0 and self.round_number > self.incremental_after_rounds


def _clean_note_excerpt(body: str, max_len: int = 200) -> tuple[str, str]:
    """清理 AiR 评论模板头尾，返回 (首行标题候选, 压缩正文摘要)"""
    cleaned = _META_RE.sub("", body)
    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _LEGACY_AI_NOTICE_MARKER in stripped:
            continue
        if _FALLBACK_NOTICE_MARKER in stripped:
            continue
        if stripped in {"## AiR Code Review", "---"}:
            continue
        lines.append(stripped)

    first_title = ""
    if lines:
        first_title = _truncate(lines[0].lstrip("#*- >`").strip(), 60)
    excerpt = _truncate(re.sub(r"\s+", " ", " ".join(lines)).strip(), max_len)
    return first_title, excerpt


def _collect_author_replies(notes: list[dict[str, Any]]) -> tuple[tuple[str, ...], bool]:
    """从 discussion 后续回复中收集作者/人工回复并识别显式驳回信号"""
    replies: list[str] = []
    dismissed = False
    for note in notes:
        if not isinstance(note, dict) or note.get("system") is True:
            continue
        body = str(note.get("body") or "").strip()
        if not body or parse_mr_meta(body) or _LEGACY_AI_NOTICE_MARKER in body:
            continue
        compact = re.sub(r"\s+", " ", body).strip()
        replies.append(_truncate(compact, 200))
        lowered = compact.lower()
        if any(keyword in lowered for keyword in _DISMISS_KEYWORDS):
            dismissed = True
    return tuple(replies), dismissed


def parse_historical_mr_comments(
    discussions: list[dict[str, Any]],
) -> tuple[list[HistoricalMrComment], list[MrRunRecord]]:
    """解析 MR 上的历史 AiR 评论（兼容新元数据与旧版无元数据评论）"""
    comments: list[HistoricalMrComment] = []
    run_records: list[MrRunRecord] = []

    for discussion in discussions:
        if not isinstance(discussion, dict):
            continue
        notes = discussion.get("notes")
        if not isinstance(notes, list) or not notes:
            continue
        first_note = notes[0]
        if not isinstance(first_note, dict) or first_note.get("system") is True:
            continue

        first_body = str(first_note.get("body") or "")
        meta = parse_mr_meta(first_body)
        is_air_note = bool(meta) or (_LEGACY_AI_NOTICE_MARKER in first_body)
        if not is_air_note:
            continue

        discussion_id = str(discussion.get("id") or "")
        note_id = _safe_int(first_note.get("id"))
        resolvable = bool(first_note.get("resolvable", False))
        resolved = bool(first_note.get("resolved", False))
        created_at = str(first_note.get("created_at") or "").strip()
        author_replies, author_dismissed = _collect_author_replies(notes[1:])
        derived_title, body_excerpt = _clean_note_excerpt(first_body)

        kind = str(meta.get("kind") or "").strip()
        if kind == "mr_finding":
            round_number = _safe_int(meta.get("round")) or 0
            head_sha = str(meta.get("head_sha") or "").strip()
            base_sha = str(meta.get("base_sha") or "").strip()
            pipeline_id = str(meta.get("pipeline_id") or "").strip()
            file_path = _normalize_path(str(meta.get("path") or ""))
            line = _safe_int(meta.get("line"))
            severity = str(meta.get("severity") or "").strip().lower()
            category = str(meta.get("category") or "").strip().lower()
            title = str(meta.get("title") or "").strip() or derived_title
            fingerprint = str(meta.get("fingerprint") or "").strip() or compute_finding_fingerprint(
                file_path,
                title or body_excerpt,
            )
            comments.append(
                HistoricalMrComment(
                    discussion_id=discussion_id,
                    note_id=note_id,
                    fingerprint=fingerprint,
                    file_path=file_path,
                    line=line,
                    severity=severity,
                    category=category,
                    title=title,
                    body_excerpt=body_excerpt,
                    resolvable=resolvable,
                    resolved=resolved,
                    round_number=round_number,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    pipeline_id=pipeline_id,
                    created_at=created_at,
                    author_replies=author_replies,
                    author_dismissed=author_dismissed,
                )
            )
            if round_number > 0 or head_sha or pipeline_id:
                run_records.append(
                    MrRunRecord(
                        round_number=round_number,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        pipeline_id=pipeline_id,
                        created_at=created_at,
                    )
                )
        elif kind == "mr_note":
            round_number = _safe_int(meta.get("round")) or 0
            head_sha = str(meta.get("head_sha") or "").strip()
            base_sha = str(meta.get("base_sha") or "").strip()
            pipeline_id = str(meta.get("pipeline_id") or "").strip()
            if round_number > 0 or head_sha or pipeline_id:
                run_records.append(
                    MrRunRecord(
                        round_number=round_number,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        pipeline_id=pipeline_id,
                        created_at=created_at,
                    )
                )
            raw_findings = meta.get("findings")
            if isinstance(raw_findings, list):
                for item in raw_findings:
                    if not isinstance(item, dict):
                        continue
                    file_path = _normalize_path(str(item.get("path") or ""))
                    line = _safe_int(item.get("line"))
                    severity = str(item.get("severity") or "minor").strip().lower()
                    category = str(item.get("category") or "").strip().lower()
                    title = str(item.get("title") or "").strip() or derived_title
                    fingerprint = str(item.get("fingerprint") or "").strip() or compute_finding_fingerprint(
                        file_path,
                        title,
                    )
                    comments.append(
                        HistoricalMrComment(
                            discussion_id=discussion_id,
                            note_id=note_id,
                            fingerprint=fingerprint,
                            file_path=file_path,
                            line=line,
                            severity=severity,
                            category=category,
                            title=title,
                            body_excerpt=title,
                            resolvable=False,
                            resolved=False,
                            round_number=round_number,
                            head_sha=head_sha,
                            base_sha=base_sha,
                            pipeline_id=pipeline_id,
                            created_at=created_at,
                            author_replies=author_replies,
                            author_dismissed=author_dismissed,
                        )
                    )
        else:
            raw_position = first_note.get("position")
            position = raw_position if isinstance(raw_position, dict) else {}
            file_path = _normalize_path(
                str(position.get("new_path") or position.get("old_path") or "")
            )
            line = _safe_int(position.get("new_line")) or _safe_int(position.get("old_line"))
            head_sha = str(position.get("head_sha") or "").strip()
            base_sha = str(position.get("base_sha") or "").strip()
            title = derived_title
            fingerprint = compute_finding_fingerprint(file_path, title or body_excerpt)
            comments.append(
                HistoricalMrComment(
                    discussion_id=discussion_id,
                    note_id=note_id,
                    fingerprint=fingerprint,
                    file_path=file_path,
                    line=line,
                    severity="",
                    category="",
                    title=title,
                    body_excerpt=body_excerpt,
                    resolvable=resolvable,
                    resolved=resolved,
                    round_number=0,
                    head_sha=head_sha,
                    base_sha=base_sha,
                    pipeline_id="",
                    created_at=created_at,
                    author_replies=author_replies,
                    author_dismissed=author_dismissed,
                )
            )
            if head_sha:
                run_records.append(
                    MrRunRecord(
                        round_number=0,
                        head_sha=head_sha,
                        base_sha=base_sha,
                        pipeline_id="",
                        created_at=created_at,
                    )
                )

    return comments, run_records


def _deduplicate_run_records(records: list[MrRunRecord]) -> list[MrRunRecord]:
    """按轮次/流水线合并来自同轮多条评论的重复运行记录"""
    merged: dict[str, MrRunRecord] = {}
    for rec in records:
        if rec.pipeline_id:
            key = f"pid:{rec.pipeline_id}"
        else:
            key = f"round:{rec.round_number}:sha:{rec.head_sha}"
        existing = merged.get(key)
        if existing is None:
            merged[key] = rec
        else:
            merged[key] = MrRunRecord(
                round_number=max(existing.round_number, rec.round_number),
                head_sha=existing.head_sha or rec.head_sha,
                base_sha=existing.base_sha or rec.base_sha,
                pipeline_id=existing.pipeline_id or rec.pipeline_id,
                created_at=existing.created_at or rec.created_at,
            )
    return list(merged.values())


def _run_sort_key(record: MrRunRecord) -> tuple[int, str, int]:
    return (_safe_int(record.pipeline_id) or 0, record.created_at, record.round_number)


def determine_mr_review_state(
    *,
    run_records: list[MrRunRecord],
    pipelines: list[dict[str, Any]] | None,
    current_sha: str,
    current_pipeline_id: str,
    ci_job_name: str,
    fetch_succeeded_job_names: Callable[[int | str], set[str] | None] | None,
    incremental_after_rounds: int,
) -> tuple[int, str, str]:
    """综合 MR 历史评论与流水线记录，计算当前审查轮次与最近一次已审 SHA。

    返回 `(round_number, last_reviewed_sha, last_reviewed_base_sha)`。
    """
    distinct_records = _deduplicate_run_records(run_records)
    records_by_pid = {
        rec.pipeline_id: rec
        for rec in distinct_records
        if rec.pipeline_id
    }
    max_recorded_round = max((rec.round_number for rec in distinct_records), default=0)

    valid_pipelines = [
        p
        for p in (pipelines or [])
        if isinstance(p, dict)
        and str(p.get("status") or "").strip().lower() not in _IGNORED_PIPELINE_STATUSES
    ]
    valid_pipelines.sort(
        key=lambda p: (
            _safe_int(p.get("id")) or 0,
            str(p.get("created_at") or "").strip(),
        ),
        reverse=True,
    )

    # 排除当前正在执行的流水线本身
    filtered_pipelines: list[dict[str, Any]] = []
    excluded_active_latest = False
    for idx, p in enumerate(valid_pipelines):
        pid_str = str(p.get("id") or "").strip()
        status = str(p.get("status") or "").strip().lower()
        sha = str(p.get("sha") or "").strip()
        if current_pipeline_id and pid_str == current_pipeline_id:
            continue
        if (
            not current_pipeline_id
            and not excluded_active_latest
            and idx == 0
            and status in _ACTIVE_PIPELINE_STATUSES
            and (not current_sha or sha == current_sha)
        ):
            excluded_active_latest = True
            continue
        filtered_pipelines.append(p)

    unified_runs: dict[str, MrRunRecord] = {}
    max_job_checks = max(incremental_after_rounds + 4, 8)
    job_checks = 0
    matched_shas_from_unrecorded_pipelines: set[str] = set()

    for p in filtered_pipelines:
        raw_pid = p.get("id")
        pid_str = str(raw_pid or "").strip()
        status = str(p.get("status") or "").strip().lower()
        sha = str(p.get("sha") or "").strip()
        created_at = str(p.get("created_at") or "").strip()

        recorded = records_by_pid.get(pid_str) if pid_str else None
        if recorded is not None:
            unified_runs[f"pid:{pid_str}"] = MrRunRecord(
                round_number=recorded.round_number,
                head_sha=recorded.head_sha or sha,
                base_sha=recorded.base_sha,
                pipeline_id=pid_str,
                created_at=created_at or recorded.created_at,
            )
            continue

        counted = False
        if (
            ci_job_name
            and fetch_succeeded_job_names is not None
            and isinstance(raw_pid, (int, str))
            and pid_str
            and job_checks < max_job_checks
        ):
            job_checks += 1
            succeeded_jobs = fetch_succeeded_job_names(raw_pid)
            if succeeded_jobs is not None:
                counted = ci_job_name in succeeded_jobs
            else:
                counted = status == "success"
        else:
            counted = status == "success"

        if not counted:
            continue

        key = f"pid:{pid_str}" if pid_str else f"psha:{sha}:{created_at}"
        unified_runs[key] = MrRunRecord(
            round_number=0,
            head_sha=sha,
            base_sha="",
            pipeline_id=pid_str,
            created_at=created_at,
        )
        if sha:
            matched_shas_from_unrecorded_pipelines.add(sha)

    # 补充未匹配到候选流水线的历史记录（如后置 stage 失败导致流水线失败，或流水线历史未拉到）
    for rec in distinct_records:
        if rec.pipeline_id:
            key = f"pid:{rec.pipeline_id}"
            if key not in unified_runs:
                unified_runs[key] = rec
            continue

        if rec.head_sha and rec.head_sha in matched_shas_from_unrecorded_pipelines:
            # 将缺少 pipeline_id 的旧评论补充字段合并到对应流水线记录，不重复计数
            for existing_key, existing in unified_runs.items():
                if existing.head_sha == rec.head_sha and existing.pipeline_id not in records_by_pid:
                    unified_runs[existing_key] = MrRunRecord(
                        round_number=max(existing.round_number, rec.round_number),
                        head_sha=existing.head_sha,
                        base_sha=existing.base_sha or rec.base_sha,
                        pipeline_id=existing.pipeline_id,
                        created_at=existing.created_at or rec.created_at,
                    )
                    break
            continue

        unified_runs[f"meta:{rec.round_number}:{rec.head_sha}"] = rec

    prior_run_count = max(max_recorded_round, len(unified_runs))
    round_number = prior_run_count + 1

    runs_with_sha = [rec for rec in unified_runs.values() if rec.head_sha]
    if not runs_with_sha:
        return round_number, "", ""

    runs_with_sha.sort(key=_run_sort_key, reverse=True)
    latest = runs_with_sha[0]
    return round_number, latest.head_sha, latest.base_sha


def build_mr_review_context(
    *,
    target: ReviewTarget,
    mr_info: dict[str, Any] | None,
    discussions: list[dict[str, Any]] | None,
    pipelines: list[dict[str, Any]] | None,
    current_pipeline_id: str,
    ci_job_name: str,
    mr_diff_base_sha: str,
    incremental_after_rounds: int,
    work_dir: str | None,
    allow_incremental: bool = True,
    fetch_succeeded_job_names: Callable[[int | str], set[str] | None] | None = None,
) -> MrReviewContext:
    """构建 MR 审查上下文并决定全量 / 增量 / 跳过策略"""
    mr_info_dict = mr_info if isinstance(mr_info, dict) else {}
    discussions_list = discussions if isinstance(discussions, list) else []
    pipelines_list = pipelines if isinstance(pipelines, list) else None

    mr_title = str(mr_info_dict.get("title") or "").strip()
    mr_description = str(mr_info_dict.get("description") or "").strip()
    raw_diff_refs = mr_info_dict.get("diff_refs")
    diff_refs = raw_diff_refs if isinstance(raw_diff_refs, dict) else {}
    api_base_sha = str(diff_refs.get("base_sha") or "").strip()
    current_base_sha = mr_diff_base_sha.strip() or api_base_sha or (target.before_sha or "").strip()

    historical_comments, run_records = parse_historical_mr_comments(discussions_list)
    unresolved_comments = [
        comment
        for comment in historical_comments
        if comment.resolvable and not comment.resolved and not comment.author_dismissed
    ]

    round_number, last_reviewed_sha, last_reviewed_base_sha = determine_mr_review_state(
        run_records=run_records,
        pipelines=pipelines_list,
        current_sha=target.after_sha,
        current_pipeline_id=current_pipeline_id,
        ci_job_name=ci_job_name,
        fetch_succeeded_job_names=fetch_succeeded_job_names,
        incremental_after_rounds=incremental_after_rounds,
    )

    review_mode: Literal["full", "incremental", "skip_no_changes"] = "full"
    fallback_reason = ""
    effective_target = target

    if (
        allow_incremental
        and incremental_after_rounds > 0
        and round_number > incremental_after_rounds
    ):
        if not last_reviewed_sha:
            fallback_reason = "未找到上次已审提交记录，已回退全量审查"
        elif last_reviewed_sha == target.after_sha:
            review_mode = "skip_no_changes"
        elif not _git_commit_exists(last_reviewed_sha, work_dir):
            fallback_reason = "上次已审提交在本地仓库不可达（可能因浅克隆或强制推送），已回退全量审查"
        elif not _git_is_ancestor(last_reviewed_sha, target.after_sha, work_dir):
            fallback_reason = "检测到分支变基或强制推送，已回退全量审查"
        elif (
            last_reviewed_base_sha
            and current_base_sha
            and last_reviewed_base_sha != current_base_sha
        ) or (
            current_base_sha
            and _git_commit_exists(current_base_sha, work_dir)
            and not _git_is_ancestor(current_base_sha, last_reviewed_sha, work_dir)
        ):
            fallback_reason = "MR 基准已更新（可能合入了目标分支），为避免带入无关提交，已回退全量审查"
        elif not _git_diff_has_changes(last_reviewed_sha, target.after_sha, work_dir):
            review_mode = "skip_no_changes"
        else:
            review_mode = "incremental"
            effective_target = ReviewTarget.from_range(
                last_reviewed_sha,
                target.after_sha,
                work_dir=work_dir,
            )

    return MrReviewContext(
        round_number=round_number,
        incremental_after_rounds=incremental_after_rounds,
        review_mode=review_mode,
        fallback_reason=fallback_reason,
        last_reviewed_sha=last_reviewed_sha,
        current_base_sha=current_base_sha,
        mr_title=mr_title,
        mr_description=mr_description,
        historical_comments=historical_comments,
        unresolved_comments=unresolved_comments,
        effective_target=effective_target,
    )


def _sanitize_background_text(text: str) -> str:
    """移除 ocr 保留标签与控制字符，避免触发 --background-file 校验中止"""
    cleaned = _OCR_BACKGROUND_TAG_RE.sub("", text)
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    return cleaned.strip()


def build_mr_background_markdown(
    context: MrReviewContext,
    *,
    max_chars: int = 6000,
) -> str:
    """构造传递给 `ocr --background-file` 的 MR 目标、轮次约束与历史意见上下文"""
    sections: list[str] = []

    if context.mr_title or context.mr_description:
        goal_lines = ["## MR 目标与背景"]
        if context.mr_title:
            goal_lines.append(f"- 标题：{context.mr_title}")
        if context.mr_description:
            goal_lines.append(f"- 描述：{_truncate(context.mr_description, 1500)}")
        sections.append("\n".join(goal_lines))

    round_lines = ["## 当前审查轮次与要求"]
    if context.review_mode == "incremental" and context.last_reviewed_sha:
        round_lines.append(
            f"- 第 {context.round_number} 轮审查（已超过 {context.incremental_after_rounds} 轮，"
            f"本次仅针对 `{context.last_reviewed_sha[:8]}..{context.effective_target.after_sha[:8]}` 新增代码进行增量审查）"
        )
    elif context.fallback_reason:
        round_lines.append(
            f"- 第 {context.round_number} 轮审查（{context.fallback_reason}）"
        )
    else:
        round_lines.append(f"- 第 {context.round_number} 轮审查（全量 MR diff）")

    round_lines.extend([
        "- 核心聚焦：需求目标是否达成、与现有系统/契约兼容性、是否影响其他功能或引入回归缺陷。",
        "- 同类问题一次性全部指出：发现某类问题时需排查本次改动涉及的全部位置一次列出。",
        "- 严控噪音：忽略纯代码风格、命名偏好、轻微冗余及注释措辞等无关紧要问题。",
    ])
    sections.append("\n".join(round_lines))

    if context.historical_comments:
        history_lines = [
            "## 历史轮次已提出意见（严禁重复提出；若作者已说明原因请尊重上下文）"
        ]
        recent_history = context.historical_comments[-30:]
        for item in recent_history:
            if item.author_dismissed:
                status = "[作者已说明/忽略]"
            elif item.resolvable and item.resolved:
                status = "[已解决]"
            elif item.resolvable:
                status = "[未解决]"
            else:
                status = "[历史提示]"

            loc = item.file_path or "(全局)"
            if item.line:
                loc = f"{loc}:{item.line}"
            summary = item.title or item.body_excerpt or "(无标题)"
            entry = f"- {status} `{loc}` {summary}"
            if item.author_replies:
                entry += f"（作者回复：{_truncate(item.author_replies[-1], 120)}）"
            history_lines.append(entry)
        sections.append("\n".join(history_lines))

    raw = "\n\n".join(sections)
    sanitized = _sanitize_background_text(raw)
    if not sanitized:
        return ""
    if len(sanitized) <= max_chars:
        return sanitized
    return _truncate(sanitized, max_chars)


def comment_line(comment: ReviewComment) -> int | None:
    """提取审查评论的起始行号（优先新文件行号）"""
    if comment.start_line is None:
        return None
    return comment.start_line.new_line or comment.start_line.old_line


def _is_duplicate_of_history(
    comment: ReviewComment,
    history: list[HistoricalMrComment],
) -> bool:
    """基于指纹、文件/行号/分类及文本相似度判定是否与历史意见重复"""
    if not history:
        return False

    file_path = _normalize_path(comment.new_path or comment.old_path)
    title = (comment.title or "").strip()
    body = comment.body.strip()
    derived_title = title or _truncate(body.splitlines()[0].lstrip("#*- >`").strip(), 60) if body else ""
    fingerprint = compute_finding_fingerprint(file_path, title or body)
    line = comment_line(comment)
    category = comment.category.strip().lower()
    norm_title = _normalize_text(derived_title)
    norm_body = _normalize_text(body[:160])
    norm_combo = _normalize_text(f"{derived_title} {body[:120]}")

    for hist in history:
        if fingerprint == hist.fingerprint:
            return True

        if not file_path or file_path != hist.file_path:
            continue

        if line is not None and hist.line is not None and abs(line - hist.line) <= 5:
            if category and hist.category and category == hist.category:
                return True
            hist_combo = _normalize_text(f"{hist.title} {hist.body_excerpt[:120]}")
            if (
                norm_combo
                and hist_combo
                and SequenceMatcher(None, norm_combo, hist_combo).ratio() >= 0.55
            ):
                return True

        hist_title = _normalize_text(hist.title)
        if (
            len(norm_title) >= 6
            and len(hist_title) >= 6
            and SequenceMatcher(None, norm_title, hist_title).ratio() >= 0.75
        ):
            return True

        hist_body = _normalize_text(hist.body_excerpt[:160])
        if (
            len(norm_body) >= 20
            and len(hist_body) >= 20
            and SequenceMatcher(None, norm_body, hist_body).ratio() >= 0.70
        ):
            return True

    return False


def filter_mr_result(
    result: ReviewResult,
    context: MrReviewContext,
    *,
    ignore_minor_categories: list[str] | tuple[str, ...],
    notify_min_severity: NotifyLevel = "all",
) -> ReviewResult:
    """执行确定性噪音过滤与历史评论去重，并更新上下文计数"""
    ignore_set = {cat.strip().lower() for cat in ignore_minor_categories if cat.strip()}
    kept: list[ReviewComment] = []
    duplicate_count = 0
    noise_count = 0

    for comment in result.comments:
        category = comment.category.strip().lower()
        if comment.severity == "minor" and category in ignore_set:
            noise_count += 1
            continue
        if _is_duplicate_of_history(comment, context.historical_comments):
            duplicate_count += 1
            continue
        kept.append(comment)

    context.filtered_duplicate_count = duplicate_count
    context.filtered_noise_count = noise_count

    if duplicate_count == 0 and noise_count == 0:
        return result

    return rebuild_review_result(result, kept, notify_min_severity)
