from dataclasses import dataclass, field
import logging
import os
import subprocess

logger = logging.getLogger(__name__)

# CI_COMMIT_BEFORE_SHA 为全零表示首次 push 或 force push
_ZERO_SHA = "0" * 40


@dataclass
class CommitInfo:
    """单个 commit 的元信息"""

    sha: str  # 完整 SHA
    short_sha: str  # 短 SHA（前 8 位）
    author: str  # 提交人
    email: str  # 提交人邮箱
    date: str  # 提交时间（ISO 格式）
    subject: str  # 提交标题


@dataclass
class ReviewTarget:
    """审查目标：一次 push / MR 或手动指定的提交范围"""

    commits: list[str] = field(default_factory=list)  # commit SHA 列表（从旧到新）
    before_sha: str | None = None  # 区间起点 SHA（用于 --from .. --to）
    after_sha: str = ""  # 区间终点 SHA
    commit_infos: list[CommitInfo] = field(default_factory=list)  # commit 详细信息
    changed_files: list[str] = field(default_factory=list)  # 变更文件路径列表（去重保序）
    use_range: bool = False  # 是否强制走区间 diff（MR / --from --to / 有效 push 范围）

    @property
    def has_range(self) -> bool:
        """是否应按区间（--from .. --to）交给 OCR 审查"""
        return bool(
            self.before_sha
            and self.after_sha
            and self.before_sha != _ZERO_SHA
            and self.before_sha != self.after_sha
            and (self.use_range or len(self.commits) != 1)
        )

    @staticmethod
    def from_commit(sha: str, work_dir: str | None = None) -> "ReviewTarget":
        """从单个 commit 构建审查目标"""
        logger.info("从单个 commit 构建审查目标：%s", sha)
        infos = _git_commit_infos([sha], work_dir)
        changed_files = _git_changed_files([sha], None, sha, work_dir)
        return ReviewTarget(
            commits=[sha],
            after_sha=sha,
            commit_infos=infos,
            changed_files=changed_files,
            use_range=False,
        )

    @staticmethod
    def from_range(
        before_sha: str,
        after_sha: str = "HEAD",
        work_dir: str | None = None,
    ) -> "ReviewTarget":
        """从显式 Git 区间（from..to）构建审查目标"""
        logger.info("从区间构建审查目标：%s..%s", before_sha, after_sha)
        commits = _git_log_range(before_sha, after_sha, work_dir)
        infos = _git_commit_infos(commits, work_dir) if commits else _git_commit_infos([after_sha], work_dir)
        changed_files = _git_changed_files(commits, before_sha, after_sha, work_dir)
        return ReviewTarget(
            commits=commits or [after_sha],
            before_sha=before_sha,
            after_sha=after_sha,
            commit_infos=infos,
            changed_files=changed_files,
            use_range=True,
        )

    @staticmethod
    def from_ci_env(work_dir: str | None = None) -> "ReviewTarget":
        """从 CI 环境变量构建审查目标

        MR Pipeline 优先使用 CI_MERGE_REQUEST_DIFF_BASE_SHA..CI_COMMIT_SHA；
        Push Pipeline 使用 CI_COMMIT_BEFORE_SHA..CI_COMMIT_SHA。
        """
        after_sha = os.getenv("CI_COMMIT_SHA", "").strip()
        mr_base_sha = os.getenv("CI_MERGE_REQUEST_DIFF_BASE_SHA", "").strip()
        before_sha = mr_base_sha or os.getenv("CI_COMMIT_BEFORE_SHA", "").strip()

        if not after_sha:
            raise ValueError("CI_COMMIT_SHA 环境变量未设置，无法自动检测 commit 范围")

        logger.info("CI 环境检测：before=%s, after=%s", before_sha or "(未设置)", after_sha)

        if not before_sha or before_sha == _ZERO_SHA or before_sha == after_sha:
            logger.info("首次 push / force push / before==after，降级为单 commit 审查")
            infos = _git_commit_infos([after_sha], work_dir)
            changed_files = _git_changed_files([after_sha], None, after_sha, work_dir)
            return ReviewTarget(
                commits=[after_sha],
                after_sha=after_sha,
                commit_infos=infos,
                changed_files=changed_files,
                use_range=False,
            )

        commits = _git_log_range(before_sha, after_sha, work_dir)
        if not commits:
            if mr_base_sha:
                logger.warning("MR 模式下 git log 未返回 commit，仍保留 MR 基准区间审查")
                infos = _git_commit_infos([after_sha], work_dir)
                changed_files = _git_changed_files([], before_sha, after_sha, work_dir)
                return ReviewTarget(
                    commits=[after_sha],
                    before_sha=before_sha,
                    after_sha=after_sha,
                    commit_infos=infos,
                    changed_files=changed_files,
                    use_range=True,
                )
            logger.warning("git log 未返回 commit，降级为单 commit 审查")
            infos = _git_commit_infos([after_sha], work_dir)
            changed_files = _git_changed_files([after_sha], None, after_sha, work_dir)
            return ReviewTarget(
                commits=[after_sha],
                before_sha=before_sha,
                after_sha=after_sha,
                commit_infos=infos,
                changed_files=changed_files,
                use_range=False,
            )

        logger.info("检测到 %d 个 commit", len(commits))
        infos = _git_commit_infos(commits, work_dir)
        changed_files = _git_changed_files(commits, before_sha, after_sha, work_dir)
        return ReviewTarget(
            commits=commits,
            before_sha=before_sha,
            after_sha=after_sha,
            commit_infos=infos,
            changed_files=changed_files,
            use_range=True,
        )


def _git(*args: str, work_dir: str | None = None) -> subprocess.CompletedProcess[str]:
    """运行一条 git 命令；通过 -c safe.directory=* 绕过 CI 中的所有者校验"""
    cmd = ["git", "-c", "safe.directory=*", *args]
    logger.debug("执行命令：%s", " ".join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, cwd=work_dir, check=True)


def _git_probe(*args: str, work_dir: str | None = None) -> subprocess.CompletedProcess[str] | None:
    """运行只读 git 检查命令（不抛异常）"""
    cmd = ["git", "-c", "safe.directory=*", *args]
    logger.debug("执行检查命令：%s", " ".join(cmd))
    try:
        return subprocess.run(cmd, capture_output=True, text=True, cwd=work_dir, check=False)
    except OSError as exc:
        logger.debug("执行 git 检查失败：%s", exc)
        return None


def _git_commit_exists(sha: str, work_dir: str | None = None) -> bool:
    """检查给定 commit SHA 是否存在于本地仓库"""
    cleaned = sha.strip()
    if not cleaned:
        return False
    proc = _git_probe("cat-file", "-e", f"{cleaned}^{{commit}}", work_dir=work_dir)
    return proc is not None and proc.returncode == 0


def _git_is_ancestor(ancestor: str, descendant: str, work_dir: str | None = None) -> bool:
    """检查 ancestor 是否为 descendant 的祖先提交"""
    anc = ancestor.strip()
    desc = descendant.strip()
    if not anc or not desc:
        return False
    proc = _git_probe("merge-base", "--is-ancestor", anc, desc, work_dir=work_dir)
    return proc is not None and proc.returncode == 0


def _git_diff_has_changes(before_sha: str, after_sha: str, work_dir: str | None = None) -> bool:
    """检查两个提交区间之间是否存在实际文件改动"""
    before = before_sha.strip()
    after = after_sha.strip()
    if not before or not after or before == after:
        return False
    proc = _git_probe("diff", "--name-only", f"{before}..{after}", work_dir=work_dir)
    return proc is not None and proc.returncode == 0 and bool(proc.stdout.strip())


def _git_log_range(before_sha: str, after_sha: str, work_dir: str | None = None) -> list[str]:
    """通过 git log 获取两个 SHA 之间的 commit 列表（从旧到新）"""
    try:
        result = _git("log", "--format=%H", "--reverse", f"{before_sha}..{after_sha}", work_dir=work_dir)
        return [line.strip() for line in result.stdout.strip().splitlines() if line.strip()]
    except subprocess.CalledProcessError as e:
        logger.error("git log 失败：%s", e.stderr.strip())
        return []


def _git_commit_infos(shas: list[str], work_dir: str | None = None) -> list[CommitInfo]:
    """通过 git log 获取 commit 的详细信息（提交人、时间、标题）"""
    if not shas:
        return []
    sep = "<|>"
    fmt = sep.join(["%H", "%h", "%an", "%ae", "%ai", "%s"])
    try:
        result = _git("log", f"--format={fmt}", "--no-walk", *shas, work_dir=work_dir)
        infos: list[CommitInfo] = []
        for line in result.stdout.strip().splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(sep)
            if len(parts) >= 6:
                infos.append(CommitInfo(
                    sha=parts[0],
                    short_sha=parts[1],
                    author=parts[2],
                    email=parts[3],
                    date=parts[4],
                    subject=parts[5],
                ))
        sha_order = {sha: i for i, sha in enumerate(shas)}
        infos.sort(key=lambda c: sha_order.get(c.sha, 0))
        return infos
    except subprocess.CalledProcessError as e:
        logger.error("获取 commit 信息失败：%s", e.stderr.strip())
        return []


def _git_changed_files(
    commits: list[str],
    before_sha: str | None,
    after_sha: str,
    work_dir: str | None = None,
) -> list[str]:
    """获取本次审查范围涉及的变更文件路径列表（去重保序）"""
    try:
        if before_sha and before_sha != _ZERO_SHA and before_sha != after_sha:
            result = _git("diff", "--name-only", f"{before_sha}..{after_sha}", work_dir=work_dir)
        elif commits:
            result = _git("show", "--pretty=", "--name-only", *commits, work_dir=work_dir)
        else:
            return []
    except subprocess.CalledProcessError as e:
        logger.warning("获取变更文件列表失败：%s", e.stderr.strip())
        return []

    seen: set[str] = set()
    files: list[str] = []
    for line in result.stdout.splitlines():
        path = line.strip()
        if path and path not in seen:
            seen.add(path)
            files.append(path)
    return files
