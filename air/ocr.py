import json
import logging
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from air.config import AppConfig, NotifyLevel
from air.models import (
    ReviewComment,
    ReviewLine,
    ReviewResult,
    ReviewSeverity,
    map_ocr_severity,
    meets_severity,
)
from air.target import ReviewTarget

logger = logging.getLogger(__name__)

_CUSTOM_PROVIDER_NAME = "air-env"
_MAX_OCR_ERROR_DETAIL_CHARS = 4000
_OCR_ERROR_HEAD_CHARS = 800
_OCR_ERROR_TAIL_CHARS = 3000
_SEVERITY_LABELS: dict[ReviewSeverity, str] = {
    "blocker": "🔴 BLOCKER",
    "major": "🟠 MAJOR",
    "minor": "⚪ MINOR",
}
_SEVERITY_RANK: dict[ReviewSeverity, int] = {
    "blocker": 0,
    "major": 1,
    "minor": 2,
}


def _extract_title(content: str, max_len: int = 60) -> str:
    """从 OCR 评论正文提取简洁中文标题"""
    first_line = ""
    for line in content.splitlines():
        candidate = line.strip().lstrip("#*- >`").strip()
        if candidate:
            first_line = candidate
            break
    if not first_line:
        return "代码审查问题"

    # 截断到第一个句号/分号/感叹号，避免标题过长
    clause = re.split(r"[。！？；;\n]", first_line, maxsplit=1)[0].strip()
    text = re.sub(r"\s+", " ", clause or first_line).strip()
    if len(text) <= max_len:
        return text
    return f"{text[: max_len - 1].rstrip()}…"


def _format_location(comment: ReviewComment) -> str:
    path = comment.new_path or comment.old_path or "(全局)"
    if comment.start_line is None:
        return path
    start = comment.start_line.new_line or comment.start_line.old_line
    if comment.end_line is not None and comment.end_line != comment.start_line:
        end = comment.end_line.new_line or comment.end_line.old_line
        if start and end:
            return f"{path}:{start}-{end}"
    return f"{path}:{start}" if start else path


def _render_summary_body(
    comments: list[ReviewComment],
    summary: dict[str, Any],
    notify_min_severity: NotifyLevel,
) -> str:
    """根据 OCR 结构化结果生成确定性的中文 Markdown 摘要"""
    files_reviewed = summary.get("files_reviewed")
    elapsed = summary.get("elapsed")
    meta_parts: list[str] = []
    if isinstance(files_reviewed, int):
        meta_parts.append(f"审核文件 {files_reviewed} 个")
    meta_parts.append(f"发现问题 {len(comments)} 条")
    if isinstance(elapsed, str) and elapsed.strip():
        meta_parts.append(f"耗时 {elapsed.strip()}")

    if not comments:
        return f"## Code Review 摘要\n\n{'，'.join(meta_parts)}。未发现明显问题。"

    counts: dict[ReviewSeverity, int] = {"blocker": 0, "major": 0, "minor": 0}
    for comment in comments:
        counts[comment.severity] += 1

    if notify_min_severity == "all":
        display_comments = list(comments)
    else:
        notifiable = [c for c in comments if meets_severity(c.severity, notify_min_severity)]
        display_comments = notifiable or list(comments)
    display_comments = sorted(display_comments, key=lambda c: _SEVERITY_RANK[c.severity])

    lines = [
        "## Code Review 摘要",
        "",
        (
            f"{'，'.join(meta_parts)}"
            f"（blocker: {counts['blocker']} / major: {counts['major']} / minor: {counts['minor']}）。"
        ),
        "",
    ]

    for idx, comment in enumerate(display_comments, 1):
        badge = _SEVERITY_LABELS[comment.severity]
        cat = f" `{comment.category}`" if comment.category else ""
        loc = _format_location(comment)
        lines.append(f"{idx}. **{badge}**{cat} `{loc}`")
        lines.append(f"   {comment.body}")

    suppressed = len(comments) - len(display_comments)
    if suppressed > 0:
        lines.append("")
        lines.append(f"> 另有 {suppressed} 条低于 `{notify_min_severity}` 级别的提示已省略。")

    return "\n".join(lines)


def _render_raw_ocr_report(payload: dict[str, Any]) -> str:
    """将 OpenCodeReview JSON 完整还原为保留全部原文与代码片段的 Markdown 报告"""
    lines: list[str] = []
    message = str(payload.get("message") or "").strip()
    summary = payload.get("summary")
    summary_dict = summary if isinstance(summary, dict) else {}
    llm = payload.get("llm")
    llm_dict = llm if isinstance(llm, dict) else {}

    meta_parts: list[str] = []
    if model := str(llm_dict.get("model") or "").strip():
        meta_parts.append(f"模型 `{model}`")
    files_reviewed = summary_dict.get("files_reviewed")
    if isinstance(files_reviewed, int):
        meta_parts.append(f"审核文件 {files_reviewed} 个")
    raw_comments = payload.get("comments")
    comments_list = raw_comments if isinstance(raw_comments, list) else []
    meta_parts.append(f"评论 {len(comments_list)} 条")
    if elapsed := str(summary_dict.get("elapsed") or "").strip():
        meta_parts.append(f"耗时 {elapsed}")
    total_tokens = summary_dict.get("total_tokens")
    if isinstance(total_tokens, int) and total_tokens > 0:
        meta_parts.append(f"Tokens {total_tokens}")

    if message:
        lines.append(f"**{message}**")
        lines.append("")
    if meta_parts:
        lines.append(f"- 统计：{' · '.join(meta_parts)}")

    if not comments_list:
        return "\n".join(lines).strip()

    for idx, item in enumerate(comments_list, 1):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        path = str(item.get("path") or "(全局)").strip()
        start_line = item.get("start_line")
        end_line = item.get("end_line")
        loc = path
        if isinstance(start_line, int) and start_line > 0:
            if isinstance(end_line, int) and end_line > start_line:
                loc = f"{path}:{start_line}-{end_line}"
            else:
                loc = f"{path}:{start_line}"
        raw_sev = str(item.get("severity") or "unknown").strip()
        raw_cat = str(item.get("category") or "").strip()
        tag = f"[{raw_sev}]" + (f"[{raw_cat}]" if raw_cat else "")

        lines.append("")
        lines.append(f"### {idx}. `{tag}` `{loc}`")
        existing_code = str(item.get("existing_code") or "").rstrip("\n")
        if existing_code:
            lines.append("")
            lines.append("```")
            lines.append(existing_code)
            lines.append("```")
        lines.append("")
        lines.append(content)

    return "\n".join(lines).strip()


def parse_ocr_payload(
    payload: dict[str, Any],
    notify_min_severity: NotifyLevel = "all",
) -> ReviewResult:
    """将 OpenCodeReview JSON 输出映射为 AiR ReviewResult"""
    raw_comments = payload.get("comments")
    if not isinstance(raw_comments, list):
        raw_comments = []

    comments: list[ReviewComment] = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue

        path = str(item.get("path") or "").strip() or None
        raw_start = item.get("start_line")
        raw_end = item.get("end_line")
        start_line: ReviewLine | None = None
        end_line: ReviewLine | None = None
        if path and isinstance(raw_start, int) and raw_start > 0:
            start_line = ReviewLine(new_line=raw_start)
            if isinstance(raw_end, int) and raw_end > raw_start:
                end_line = ReviewLine(new_line=raw_end)

        severity = map_ocr_severity(str(item.get("severity") or ""))
        category = str(item.get("category") or "").strip()
        existing_code = str(item.get("existing_code") or "")
        comments.append(
            ReviewComment(
                body=content,
                title=_extract_title(content),
                severity=severity,
                category=category,
                existing_code=existing_code,
                old_path=path if start_line is not None else None,
                new_path=path if start_line is not None else None,
                start_line=start_line,
                end_line=end_line,
            )
        )

    summary = payload.get("summary")
    summary_dict = summary if isinstance(summary, dict) else {}
    if notify_min_severity == "all":
        should_notify = True
    else:
        should_notify = any(
            meets_severity(comment.severity, notify_min_severity)
            for comment in comments
        )
    body = _render_summary_body(comments, summary_dict, notify_min_severity)
    raw_report = _render_raw_ocr_report(payload)

    raw_files = summary_dict.get("files_reviewed")
    files_reviewed = raw_files if isinstance(raw_files, int) and not isinstance(raw_files, bool) and raw_files >= 0 else None
    elapsed = str(summary_dict.get("elapsed") or "").strip()

    return ReviewResult(
        body=body,
        raw_report=raw_report,
        comments=comments,
        resolved_issues=[],
        should_notify=should_notify,
        files_reviewed=files_reviewed,
        elapsed=elapsed,
    )


def rebuild_review_result(
    result: ReviewResult,
    comments: list[ReviewComment],
    notify_min_severity: NotifyLevel = "all",
) -> ReviewResult:
    """在过滤评论后重建 ReviewResult 摘要与通知标记"""
    if notify_min_severity == "all":
        should_notify = True
    else:
        should_notify = any(
            meets_severity(comment.severity, notify_min_severity)
            for comment in comments
        )
    summary_dict: dict[str, Any] = {}
    if result.files_reviewed is not None:
        summary_dict["files_reviewed"] = result.files_reviewed
    if result.elapsed:
        summary_dict["elapsed"] = result.elapsed
    body = _render_summary_body(comments, summary_dict, notify_min_severity)
    return result.model_copy(
        update={
            "comments": comments,
            "body": body,
            "should_notify": should_notify,
        }
    )


def resolve_default_mr_rule_path() -> str:
    """解析内置 MR 审查规则文件 rules/mr-review.json"""
    candidates = (
        Path(__file__).resolve().parent.parent / "rules" / "mr-review.json",
        Path("/app/rules/mr-review.json"),
        Path.cwd() / "rules" / "mr-review.json",
    )
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return ""


def _build_temp_ocr_config(config: AppConfig) -> dict[str, Any]:
    """根据环境变量构造隔离的 ~/.opencodereview/config.json"""
    protocol = config.ocr_llm_protocol or "openai"
    model = config.ocr_model or config.ocr_llm_model
    ocr_cfg: dict[str, Any] = {
        "language": config.ocr_language,
    }
    if model:
        ocr_cfg["model"] = model

    if config.ocr_llm_url:
        provider_cfg: dict[str, Any] = {
            "url": config.ocr_llm_url,
            "protocol": protocol,
        }
        if config.ocr_llm_api_key:
            provider_cfg["api_key"] = config.ocr_llm_api_key
        ocr_cfg["provider"] = _CUSTOM_PROVIDER_NAME
        ocr_cfg["custom_providers"] = {_CUSTOM_PROVIDER_NAME: provider_cfg}
    elif config.ocr_llm_api_key:
        builtin_provider = "anthropic" if protocol == "anthropic" else "openai"
        ocr_cfg["provider"] = builtin_provider
        ocr_cfg["providers"] = {
            builtin_provider: {"api_key": config.ocr_llm_api_key},
        }

    return ocr_cfg


def _truncate_preserving_tail(text: str, max_chars: int = _MAX_OCR_ERROR_DETAIL_CHARS) -> str:
    """保留失败输出首尾关键上下文，避免 ocr 末尾的 Error 信息被前段 JSON 截断"""
    if len(text) <= max_chars:
        return text
    head = text[:_OCR_ERROR_HEAD_CHARS].rstrip()
    tail = text[-_OCR_ERROR_TAIL_CHARS:].lstrip()
    omitted = len(text) - len(head) - len(tail)
    if omitted <= 0:
        return text
    return f"{head}\n... (已省略 {omitted} 字符，完整输出见上方错误日志) ...\n{tail}"


def _extract_failed_output_summary(output_path: Path, *, has_retry_report_in_logs: bool) -> str:
    """在临时目录清理前提取 ocr-result.json 中的失败诊断字段"""
    if not output_path.is_file():
        return ""
    try:
        raw = output_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not raw:
        return ""

    try:
        payload = json.loads(raw)
    except ValueError:
        return f"结果文件：{raw}"

    if not isinstance(payload, dict):
        return f"结果文件：{raw}"

    parts: list[str] = []
    if error := str(payload.get("error") or "").strip():
        parts.append(f"error={error}")
    if message := str(payload.get("message") or "").strip():
        parts.append(f"message={message}")
    if (retry_report := payload.get("retry_report")) and not has_retry_report_in_logs:
        parts.append(f"retry_report={json.dumps(retry_report, ensure_ascii=False)}")
    if not parts:
        return ""
    return "结果文件诊断：" + "; ".join(parts)


def _format_ocr_failure_detail(
    stderr: str,
    stdout: str,
    output_path: Path,
    returncode: int,
) -> str:
    """汇总 ocr 非零退出时的完整错误信息并记录 ERROR 日志"""
    clean_stderr = stderr.strip()
    clean_stdout = stdout.strip()

    if clean_stderr:
        for line in clean_stderr.splitlines():
            logger.error("[ocr stderr] %s", line)
    if clean_stdout:
        for line in clean_stdout.splitlines():
            logger.error("[ocr stdout] %s", line)

    has_retry_report = '"retry_report"' in clean_stderr or '"retry_report"' in clean_stdout
    output_summary = _extract_failed_output_summary(
        output_path,
        has_retry_report_in_logs=has_retry_report,
    )
    if output_summary:
        logger.error("[ocr output] %s", output_summary)

    parts: list[str] = []
    if clean_stderr:
        parts.append(clean_stderr)
    if clean_stdout and clean_stdout != clean_stderr:
        parts.append(f"[stdout]\n{clean_stdout}")
    if output_summary:
        parts.append(output_summary)

    combined = "\n".join(parts).strip()
    if not combined:
        return f"exit={returncode}"
    return _truncate_preserving_tail(combined)


class OcrReviewer:
    """OpenCodeReview (ocr) CLI 审查适配器"""

    def __init__(self, config: AppConfig):
        self.config = config

    def build_command(
        self,
        target: ReviewTarget,
        output_path: Path,
        *,
        background_file: Path | None = None,
    ) -> list[str]:
        """构造 ocr review CLI 命令参数"""
        cmd = [
            self.config.ocr_bin,
            "review",
            "--format",
            "json",
            "--output",
            str(output_path),
            "--audience",
            "agent",
        ]

        if self.config.work_dir:
            cmd.extend(["--repo", self.config.work_dir])

        if target.has_range and target.before_sha:
            cmd.extend(["--from", target.before_sha, "--to", target.after_sha])
        elif target.after_sha:
            cmd.extend(["--commit", target.after_sha])
        else:
            raise ValueError("ReviewTarget 缺少可审查的 commit SHA")

        rule_path = self.config.ocr_rule_path
        if not rule_path and self.config.gitlab_merge_request_iid and self.config.mr_default_rule_enabled:
            rule_path = resolve_default_mr_rule_path()

        if rule_path:
            cmd.extend(["--rule", rule_path])
        if background_file is not None:
            cmd.extend(["--background-file", str(background_file)])
        if self.config.ocr_effort:
            cmd.extend(["--effort", self.config.ocr_effort])
        if self.config.ocr_timeout_minutes > 0:
            cmd.extend(["--timeout", str(self.config.ocr_timeout_minutes)])
        if self.config.ocr_max_tokens_budget > 0:
            cmd.extend(["--max-tokens-budget", str(self.config.ocr_max_tokens_budget)])

        # 仅在复用宿主机 config.json 时透传 provider/model 覆盖；CI 环境变量模式已写入临时 config.json
        if not self.config.ocr_env_llm_configured:
            if self.config.ocr_provider:
                cmd.extend(["--provider", self.config.ocr_provider])
            if self.config.ocr_model:
                cmd.extend(["--model", self.config.ocr_model])

        return cmd

    def _build_env(self, temp_home: Path | None) -> dict[str, str]:
        env = os.environ.copy()
        if temp_home is not None:
            env["HOME"] = str(temp_home)
        # 确保隔离 HOME 或 CI 容器中 git 子进程不触发 dubious ownership 错误
        env["GIT_CONFIG_COUNT"] = "1"
        env["GIT_CONFIG_KEY_0"] = "safe.directory"
        env["GIT_CONFIG_VALUE_0"] = "*"
        return env

    def review(self, target: ReviewTarget, *, background_text: str = "") -> ReviewResult:
        """调用外部 ocr CLI 执行代码审查并返回结构化 ReviewResult"""
        with tempfile.TemporaryDirectory(prefix="air-ocr-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            output_path = tmp_path / "ocr-result.json"

            temp_home: Path | None = None
            if self.config.ocr_env_llm_configured:
                temp_home = tmp_path / "home"
                cfg_dir = temp_home / ".opencodereview"
                cfg_dir.mkdir(parents=True, mode=0o700)
                cfg_file = cfg_dir / "config.json"
                cfg_file.write_text(
                    json.dumps(_build_temp_ocr_config(self.config), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                cfg_file.chmod(0o600)

            background_file: Path | None = None
            cleaned_background = background_text.strip()
            if cleaned_background:
                background_file = tmp_path / "mr-background.md"
                background_file.write_text(cleaned_background, encoding="utf-8")

            cmd = self.build_command(target, output_path, background_file=background_file)
            logger.info("调用 OCR 执行代码审查：%s", " ".join(cmd))

            try:
                proc = subprocess.run(
                    cmd,
                    cwd=self.config.work_dir or None,
                    env=self._build_env(temp_home),
                    capture_output=True,
                    text=True,
                )
            except FileNotFoundError as exc:
                raise RuntimeError(
                    f"未找到 ocr 可执行文件（{self.config.ocr_bin}），请确认已安装 OpenCodeReview CLI"
                ) from exc

            if proc.returncode != 0:
                detail = _format_ocr_failure_detail(
                    proc.stderr,
                    proc.stdout,
                    output_path,
                    proc.returncode,
                )
                raise RuntimeError(f"OCR 审查执行失败（exit={proc.returncode}）：{detail}")

            if proc.stderr.strip():
                for line in proc.stderr.strip().splitlines():
                    logger.debug("[ocr] %s", line)

            if not output_path.exists():
                raise RuntimeError(f"OCR 执行成功但未生成结果文件：{output_path}")

            try:
                payload = json.loads(output_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise RuntimeError(f"OCR 输出 JSON 解析失败：{exc}") from exc

            if not isinstance(payload, dict):
                raise RuntimeError("OCR 输出 JSON 顶层结构不是对象")

            result = parse_ocr_payload(payload, notify_min_severity=self.config.notify_min_severity)
            logger.info(
                "OCR 审查完成：评论 %d 条，should_notify=%s",
                len(result.comments),
                result.should_notify,
            )
            return result
