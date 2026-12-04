from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

ReviewSeverity = Literal["blocker", "major", "minor"]

_SEVERITY_ORDER: dict[ReviewSeverity, int] = {
    "minor": 1,
    "major": 2,
    "blocker": 3,
}

_OCR_SEVERITY_MAP: dict[str, ReviewSeverity] = {
    "critical": "blocker",
    "high": "blocker",
    "blocker": "blocker",
    "medium": "major",
    "major": "major",
    "low": "minor",
    "minor": "minor",
    "info": "minor",
}


def meets_severity(severity: ReviewSeverity, minimum: ReviewSeverity) -> bool:
    """判断严重级别是否达到或超过阈值"""
    return _SEVERITY_ORDER[severity] >= _SEVERITY_ORDER[minimum]


def map_ocr_severity(raw: str | None) -> ReviewSeverity:
    """将 OpenCodeReview 的严重级别映射为 AiR 严重级别"""
    if not raw:
        return "minor"
    return _OCR_SEVERITY_MAP.get(raw.strip().lower(), "minor")


class ReviewLine(BaseModel):
    """GitLab diff 中的一行位置"""

    model_config = ConfigDict(extra="forbid")

    old_line: int | None = Field(default=None, gt=0)
    new_line: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def validate_line(self) -> "ReviewLine":
        if self.old_line is None and self.new_line is None:
            raise ValueError("old_line 和 new_line 至少需要提供一个")
        return self


class ReviewComment(BaseModel):
    """一条结构化审查评论；无位置时作为普通 MR 评论发送"""

    model_config = ConfigDict(extra="forbid")

    body: str = Field(min_length=1)
    title: str | None = Field(default=None, min_length=1)
    severity: ReviewSeverity = "minor"
    category: str = ""
    existing_code: str = ""
    existing_issue_iid: int | None = Field(default=None, gt=0)
    old_path: str | None = Field(default=None, min_length=1)
    new_path: str | None = Field(default=None, min_length=1)
    start_line: ReviewLine | None = None
    end_line: ReviewLine | None = None

    @model_validator(mode="after")
    def validate_position(self) -> "ReviewComment":
        has_path = self.old_path is not None or self.new_path is not None
        has_line = self.start_line is not None or self.end_line is not None

        if not has_path and not has_line:
            return self
        if self.old_path is None or self.new_path is None:
            raise ValueError("行内评论必须同时提供 old_path 和 new_path")
        if self.start_line is None:
            raise ValueError("行内评论必须提供 start_line")
        return self

    @property
    def is_inline(self) -> bool:
        return self.start_line is not None

    @property
    def is_multiline(self) -> bool:
        return self.end_line is not None and self.end_line != self.start_line


class ResolvedIssue(BaseModel):
    """待关闭的历史 AiR Issue 记录"""

    model_config = ConfigDict(extra="forbid")

    iid: int = Field(gt=0)
    reason: str = Field(min_length=1)


class ReviewResult(BaseModel):
    """审查结果

    `body` 作为钉钉通知正文和 MR 回退正文。
    `raw_report` 保留 OCR 完整原始审查报告（含全部级别评论与代码片段），用于 Commit 评论发布。
    `comments` 是用于 GitLab MR 与 Issue 看板的结构化评论。
    `should_notify` 由确定性严重级别阈值决定是否推送钉钉。
    """

    model_config = ConfigDict(extra="forbid")

    body: str = ""
    raw_report: str = ""
    comments: list[ReviewComment] = Field(default_factory=list)
    resolved_issues: list[ResolvedIssue] = Field(default_factory=list)
    should_notify: bool = True
    files_reviewed: int | None = None
    elapsed: str = ""
