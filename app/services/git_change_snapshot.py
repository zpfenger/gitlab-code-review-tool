"""持久化原始 Git 变更，供日报、日度能效和重算共同读取。"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
import json
import threading
from time import monotonic

from loguru import logger

from app.models.git_change_snapshot import GitChangeSnapshot
from app.models.project import Project
from sqlalchemy.orm import Session


SHANGHAI = timezone(timedelta(hours=8), "Asia/Shanghai")
FORMAT_VERSION = 1
_guard = threading.Lock()
_locks = {}
_pins = {}


class GitProjectUnavailable(RuntimeError):
    """项目在当前 GitLab 实例不可访问（已删除/无权限），当日应按无数据处理。

    与网络/接口故障区分开：这类项目再重试也不会成功，不应阻塞其他项目和
    全公司能效，但必须留下告警让管理员修正项目配置。
    """


def business_today():
    return datetime.now(SHANGHAI).date()


def day_bounds(target_date):
    start = datetime.combine(target_date, time.min, tzinfo=SHANGHAI).astimezone(timezone.utc)
    return start, start + timedelta(days=1)


def _incomplete_reason(diffs):
    """GitLab 已明确标记的 diff 不完整原因；判定为 None 表示内容完整。"""
    for diff in diffs:
        if diff.get("too_large"):
            return "too_large"
        if diff.get("truncated"):
            return "truncated"
        if diff.get("collapsed") and not diff.get("diff"):
            return "collapsed"
    return None


def _scope_lock(key):
    with _guard:
        return _locks.setdefault(key, threading.RLock())


class SnapshotGitLabClient:
    """固定快照的只读视图；Getter 永远不访问网络。"""
    def __init__(self, payload, cache_hit=False):
        self.payload = payload
        self.cache_hit = cache_hit
        # 采集时就已确定不完整的提交（GitLab 标记 too_large/truncated/collapsed），
        # 不阻断快照发布，但要让消费端知道这些提交的 diff 是残缺的。
        self.incomplete_commits = dict(payload.get("incomplete_commits") or {})

    def get_branches(self, project_id, **kwargs):
        return deepcopy(self.payload["branches"])

    def get_commits(self, project_id, ref_name=None, exclude_merge_commits=True, **kwargs):
        shas = self.payload["branch_commits"].get(ref_name, [])
        commits = [self.payload["commits"][sha] for sha in shas]
        if exclude_merge_commits:
            commits = [c for c in commits if not c.get("is_merge_commit") and len(c.get("parent_ids") or []) < 2]
        return deepcopy(commits)

    def get_commit_diff(self, project_id, commit_sha, **kwargs):
        return deepcopy(self.payload["diffs"][commit_sha])


class GitChangeSnapshotService:
    def __init__(self, db, client_factory, source_url):
        self.db = db
        self.client_factory = client_factory
        self.source_url = (source_url or "").strip().rstrip("/")

    def _key(self, project_id, gitlab_project_id, target_date, source_url=None, version=FORMAT_VERSION):
        return (str(self.db.get_bind().url), source_url if source_url is not None else self.source_url,
                project_id, gitlab_project_id, target_date, version)

    @contextmanager
    def open_project(self, project, target_date):
        with self.db.no_autoflush:
            key = self._key(project.id, project.project_id, target_date)
        lock = _scope_lock(key)
        if not lock.acquire(timeout=1800):
            raise RuntimeError(f"Git 采集等待超时: project={project.id}, date={target_date}")
        try:
            client = self._ensure(project, target_date)
            with _guard:
                _pins[key] = _pins.get(key, 0) + 1
        finally:
            lock.release()
        try:
            yield client
        finally:
            with _guard:
                _pins[key] -= 1
                if not _pins[key]:
                    del _pins[key]

    def _ensure(self, project, target_date):
        # 独立会话只负责快照，不提交调用方尚未保存的配置或分析记录。
        with self.db.no_autoflush:
            project_id, gitlab_project_id = project.id, project.project_id
        with Session(bind=self.db.get_bind(), expire_on_commit=False) as db:
            stored_project = db.get(Project, project_id)
            if stored_project is None or stored_project.project_id != gitlab_project_id:
                raise RuntimeError("Git 采集对应项目已删除或变更")
            return self._ensure_in_session(db, stored_project, target_date)

    def _ensure_in_session(self, db, project, target_date):
        row = db.query(GitChangeSnapshot).filter_by(
            source_url=self.source_url, project_id=project.id,
            gitlab_project_id=project.project_id, stat_date=target_date,
            format_version=FORMAT_VERSION,
        ).populate_existing().first()
        if row and row.status == "complete" and row.payload:
            return SnapshotGitLabClient(json.loads(row.payload), cache_hit=True)

        if row is None:
            row = GitChangeSnapshot(source_url=self.source_url, project_id=project.id,
                                    gitlab_project_id=project.project_id, stat_date=target_date,
                                    format_version=FORMAT_VERSION)
            db.add(row)
        row.status = "running"
        row.error = None
        row.started_at = datetime.now(timezone.utc)
        db.commit()
        started = monotonic()
        try:
            payload = self._collect(project, target_date)
            incomplete = payload["incomplete_commits"]
            row.payload = json.dumps(payload, ensure_ascii=False)
            row.branches_count = len(payload["branches"])
            row.commits_count = len(payload["commits"])
            row.incomplete_count = len(incomplete)
            row.status = "complete"
            row.completed_at = datetime.now(timezone.utc)
            db.commit()
            logger.info(f"Git 快照采集完成 project={project.id}, date={target_date}, "
                        f"branches={row.branches_count}, commits={row.commits_count}, "
                        f"incomplete={row.incomplete_count}, elapsed={monotonic() - started:.2f}s")
            if incomplete:
                sample = ", ".join(list(incomplete)[:5])
                logger.warning(f"Git 快照存在不完整 diff（已标记，不阻断使用）: "
                               f"project={project.id}, date={target_date}, "
                               f"commits={len(incomplete)}, shas={sample}")
            return SnapshotGitLabClient(payload)
        except GitProjectUnavailable as exc:
            db.rollback()
            row.status = "unavailable"
            row.error = str(exc)
            row.completed_at = datetime.now(timezone.utc)
            db.commit()
            logger.warning(
                f"Git 快照跳过不可访问项目: project={project.id}, date={target_date}, {exc}"
            )
            raise
        except Exception as exc:
            db.rollback()
            row.status = "failed"
            # 不把异常响应（可能包含请求信息）存入原始快照。
            row.error = f"{type(exc).__name__}: Git 变更采集失败，请查看运行日志"
            db.commit()
            raise

    def _collect(self, project, target_date):
        client = self.client_factory(project)
        start, end = day_bounds(target_date)
        try:
            branches = client.get_branches(project.project_id, strict=True)
        except Exception as exc:
            # 403/404 说明项目本身已不可访问（删除、转移或 Token 无权限），
            # 与网络抖动不同，重试不会成功，按"当日无数据"处理。
            if getattr(exc, "response_code", None) in (403, 404):
                raise GitProjectUnavailable(
                    f"项目 {project.name}(GitLab ID {project.project_id}) 在 GitLab 不可访问"
                ) from exc
            raise
        if branches is None:
            raise RuntimeError("Git 分支采集返回无效结果")
        payload = {"timezone": "Asia/Shanghai", "since": start.isoformat(), "until": end.isoformat(),
                   "project_name": project.name, "branches": branches,
                   "branch_commits": {}, "commits": {}, "diffs": {}, "incomplete_commits": {}}
        for branch in branches:
            name = branch["name"]
            # 固定本次枚举时的分支头，避免采集中分支继续推进。
            ref = (branch.get("commit") or {}).get("id") or name
            commits = client.get_commits(project.project_id, since=start.isoformat(), until=end.isoformat(),
                                         ref_name=ref, exclude_merge_commits=False, strict=True)
            if commits is None:
                raise RuntimeError("Git 提交采集返回无效结果")
            branch_shas = []
            for commit in commits:
                sha = commit.get("id")
                if not sha:
                    raise RuntimeError("Git 提交缺少 SHA")
                value = commit.get("committed_date") or commit.get("created_at")
                if value:
                    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    if instant.tzinfo is None:
                        raise RuntimeError("Git 提交时间缺少时区")
                    if not start <= instant < end:
                        continue
                if sha not in branch_shas:
                    branch_shas.append(sha)
                if sha in payload["commits"]:
                    payload["commits"][sha]["branches"].append(name)
                    continue
                payload["commits"][sha] = dict(commit, branches=[name])
                diffs = client.get_commit_diff(project.project_id, sha, strict=True)
                if diffs is None:
                    raise RuntimeError(f"Git diff 采集返回无效结果: {sha[:8]}")
                # GitLab 已明确标记的不完整（大文件/折叠/截断）属于可判定情况：
                # 记录标记后照常发布快照，避免单个大文件阻断当日全部审查与能效。
                reason = _incomplete_reason(diffs)
                if reason:
                    payload["incomplete_commits"][sha] = reason
                payload["diffs"][sha] = diffs
            payload["branch_commits"][name] = branch_shas
        return payload

    def cleanup(self, today, retention_days):
        if retention_days < 1:
            raise ValueError("Git 数据保留天数必须大于 0")
        cutoff = today - timedelta(days=retention_days)
        deleted = 0
        # 每次只读一批元数据，不加载大 payload。
        last_id = 0
        while True:
            rows = self.db.query(GitChangeSnapshot.id, GitChangeSnapshot.source_url,
                                 GitChangeSnapshot.project_id, GitChangeSnapshot.gitlab_project_id,
                                 GitChangeSnapshot.stat_date, GitChangeSnapshot.format_version).filter(
                GitChangeSnapshot.stat_date < cutoff, GitChangeSnapshot.id > last_id,
            ).order_by(GitChangeSnapshot.id).limit(100).all()
            if not rows:
                break
            for row in rows:
                last_id = row.id
                key = self._key(row.project_id, row.gitlab_project_id, row.stat_date,
                                row.source_url, row.format_version)
                lock = _scope_lock(key)
                if not lock.acquire(blocking=False):
                    continue
                try:
                    with _guard:
                        in_use = _pins.get(key, 0)
                    if not in_use:
                        deleted += self.db.query(GitChangeSnapshot).filter_by(id=row.id).delete(synchronize_session=False)
                        self.db.commit()
                finally:
                    lock.release()
        return deleted
