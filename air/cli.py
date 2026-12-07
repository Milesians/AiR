import argparse
import logging
import os

from dotenv import load_dotenv

load_dotenv()

from air.channels.dingtalk import DingtalkChannel
from air.channels.gitlab_issues import GitLabIssueChannel
from air.channels.gitlab_mr import GitLabChannel
from air.config import AppConfig
from air.models import ReviewResult
from air.mr_review import (
    MrReviewContext,
    build_mr_background_markdown,
    build_mr_review_context,
    filter_mr_result,
)
from air.ocr import OcrReviewer
from air.target import ReviewTarget

logger = logging.getLogger(__name__)


def setup_logging(debug: bool) -> None:
    """初始化日志配置"""
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        prog="air",
        description="AiR - 基于 OpenCodeReview (ocr) 的 CI/CD 代码审查闭环工具",
    )
    parser.add_argument(
        "--debug",
        "-d",
        action="store_true",
        default=False,
        help="开启 Debug 日志模式",
    )
    parser.add_argument(
        "--work-dir",
        "-w",
        metavar="PATH",
        help="工作目录，优先级高于环境变量 AIR_WORK_DIR",
    )
    parser.add_argument(
        "--commit",
        "-c",
        metavar="SHA",
        help="指定单个 commit SHA（与 --from 互斥；都不指定则从 CI 环境变量自动检测）",
    )
    parser.add_argument(
        "--from",
        dest="from_ref",
        metavar="REF",
        help="区间审查起点（例如 main 或 commit SHA），配合 --to 使用",
    )
    parser.add_argument(
        "--to",
        dest="to_ref",
        default="HEAD",
        metavar="REF",
        help="区间审查终点（默认 HEAD，仅配合 --from 使用）",
    )
    parser.add_argument(
        "--rule",
        metavar="PATH",
        help="自定义 OCR 规则 JSON 文件路径，优先级高于 AIR_OCR_RULE",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="仅执行 OCR 审查并输出摘要，不发布 GitLab 评论/Issue，也不发送钉钉通知",
    )

    args = parser.parse_args(argv)
    if args.commit and args.from_ref:
        parser.error("--commit 与 --from 不能同时指定")
    return args


def run(
    target: ReviewTarget,
    config: AppConfig,
    *,
    dry_run: bool = False,
    auto_mr_range: bool = True,
) -> ReviewResult:
    """主流程：MR 轮次决策 → OCR 审查 → 过滤去重 → GitLab MR/Issue → 钉钉群卡片/Webhook 推送"""
    logger.info("AiR 启动：%d 个 commit, after_sha=%s", len(target.commits), target.after_sha)

    mr_context: MrReviewContext | None = None
    gitlab_channel: GitLabChannel | None = None
    effective_target = target

    if not dry_run and config.gitlab_mr_configured:
        gitlab_channel = GitLabChannel(config)
        mr_info = gitlab_channel.fetch_mr_info()
        discussions = gitlab_channel.fetch_mr_discussions()
        pipelines = gitlab_channel.fetch_mr_pipelines()
        mr_context = build_mr_review_context(
            target=target,
            mr_info=mr_info,
            discussions=discussions,
            pipelines=pipelines,
            current_pipeline_id=config.gitlab_pipeline_id,
            ci_job_name=config.gitlab_job_name,
            mr_diff_base_sha=os.getenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", "").strip(),
            incremental_after_rounds=config.mr_incremental_after_rounds,
            work_dir=config.work_dir,
            allow_incremental=auto_mr_range,
            fetch_succeeded_job_names=gitlab_channel.fetch_pipeline_succeeded_job_names,
        )
        effective_target = mr_context.effective_target
        logger.info(
            "MR 审查上下文：round=%d, mode=%s, range=%s..%s, 历史意见=%d条, 未解决=%d条",
            mr_context.round_number,
            mr_context.review_mode,
            effective_target.before_sha or "(无)",
            effective_target.after_sha or "(无)",
            len(mr_context.historical_comments),
            len(mr_context.unresolved_comments),
        )

    if mr_context is not None and mr_context.review_mode == "skip_no_changes":
        logger.info("第 %d 轮 MR 增量范围无新增改动，跳过 OCR 审查", mr_context.round_number)
        result = ReviewResult(
            body=f"## Code Review 摘要\n\n第 {mr_context.round_number} 轮无新增代码改动，已跳过重复审查。",
            should_notify=(config.notify_min_severity == "all"),
            files_reviewed=0,
        )
    else:
        background_text = build_mr_background_markdown(mr_context) if mr_context is not None else ""
        reviewer = OcrReviewer(config)
        if background_text:
            result = reviewer.review(effective_target, background_text=background_text)
        else:
            result = reviewer.review(effective_target)

        if mr_context is not None:
            result = filter_mr_result(
                result,
                mr_context,
                ignore_minor_categories=config.mr_ignore_minor_categories,
                notify_min_severity=config.notify_min_severity,
            )
            if mr_context.filtered_noise_count or mr_context.filtered_duplicate_count:
                logger.info(
                    "MR 结果过滤完成：忽略噪音=%d条, 去重历史意见=%d条, 保留=%d条",
                    mr_context.filtered_noise_count,
                    mr_context.filtered_duplicate_count,
                    len(result.comments),
                )

    logger.info(
        "审查结束：body=%d字符, comments=%d条, should_notify=%s",
        len(result.body),
        len(result.comments),
        result.should_notify,
    )

    if dry_run:
        logger.info("Dry-run 模式：跳过 GitLab MR/Issue 与钉钉推送")
        print(result.body)
        return result

    issue_channel: GitLabIssueChannel | None = None
    issue_report = None
    if config.gitlab_merge_request_iid:
        if mr_context is None or mr_context.review_mode != "skip_no_changes":
            channel = gitlab_channel or GitLabChannel(config)
            if mr_context is not None:
                gitlab_ok = channel.send(result, mr_context=mr_context)
            else:
                gitlab_ok = channel.send(result)
            if not gitlab_ok and result.comments:
                logger.warning("GitLab MR 评论推送失败或未配置")
        logger.info("当前为 MR 模式，跳过 GitLab Issue 看板同步")
    else:
        GitLabChannel(config).send_commit_comment(result, effective_target)
        issue_channel = GitLabIssueChannel(config)
        open_issues = issue_channel.fetch_open_issues()
        issue_report = issue_channel.sync(result, effective_target, open_issues)
        if issue_report.has_changes or issue_report.skipped_duplicate:
            logger.info(
                "GitLab Issue 闭环同步：新建=%d, 关闭=%d, 去重跳过=%d",
                len(issue_report.created),
                len(issue_report.closed),
                issue_report.skipped_duplicate,
            )

    if not result.should_notify:
        logger.info("本次审查未达到钉钉通知阈值，流程结束")
        return result

    logger.info("开始推送钉钉结果")
    dingtalk = DingtalkChannel(config)
    if issue_report and issue_report.has_changes:
        if mr_context is not None:
            ok = dingtalk.send(result, effective_target, issue_report=issue_report, mr_context=mr_context)
        else:
            ok = dingtalk.send(result, effective_target, issue_report=issue_report)
    else:
        if mr_context is not None:
            ok = dingtalk.send(result, effective_target, mr_context=mr_context)
        else:
            ok = dingtalk.send(result, effective_target)
    if ok:
        logger.info("钉钉结果推送完成")
        track_id = getattr(dingtalk, "last_card_track_id", None)
        if (
            issue_channel is not None
            and issue_report is not None
            and isinstance(track_id, str)
            and track_id
            and issue_report.created
        ):
            for ref in issue_report.created:
                issue_channel.attach_card_track_id(ref.iid, track_id)
    else:
        logger.warning("钉钉结果推送失败或未配置推送渠道")

    return result


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    setup_logging(args.debug)

    config = AppConfig(work_dir=args.work_dir)
    if args.rule:
        config.ocr_rule_path = args.rule

    if args.commit:
        target = ReviewTarget.from_commit(args.commit, work_dir=config.work_dir)
    elif args.from_ref:
        target = ReviewTarget.from_range(args.from_ref, args.to_ref, work_dir=config.work_dir)
    else:
        target = ReviewTarget.from_ci_env(work_dir=config.work_dir)

    run(
        target,
        config,
        dry_run=args.dry_run,
        auto_mr_range=not (args.commit or args.from_ref),
    )


if __name__ == "__main__":
    main()
