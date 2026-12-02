"""Git 原始变更预采集与清理定时入口。"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from time import monotonic

from loguru import logger

from app.database import SessionLocal
from app.models import Project, Settings
from app.security import security_service
from app.services.git_change_snapshot import GitChangeSnapshotService, GitProjectUnavailable, business_today
from app.services.gitlab_client import GitLabClient, global_gitlab_url


def register_git_snapshot_jobs(scheduler, settings):
    """启动与设置更新共用的注册规则；禁用时撤销已有任务。"""
    for job_id in ("git_snapshot_collect", "git_snapshot_cleanup"):
        scheduler.remove_job(job_id)
    if not settings.scheduler_enabled:
        return
    if settings.git_snapshot_enabled:
        scheduler.setup_daily_task(settings.git_snapshot_schedule_time, run_git_snapshot_collection,
                                   "git_snapshot_collect", name="Git 变更数据采集")
    if settings.git_snapshot_cleanup_enabled:
        scheduler.setup_daily_task(settings.git_snapshot_cleanup_time, run_git_snapshot_cleanup,
                                   "git_snapshot_cleanup", name="Git 变更数据清理")


def collect_git_snapshots(target_date=None, session_factory=SessionLocal, client_factory=None):
    target_date = target_date or business_today() - timedelta(days=1)
    started = monotonic()
    with session_factory() as db:
        settings = db.query(Settings).first()
        if not settings:
            raise RuntimeError("GitLab 全局配置缺失")
        source_url = global_gitlab_url(settings.global_gitlab_url)
        workers = max(1, min(16, settings.git_snapshot_workers or 4))
        project_ids = [p.id for p in db.query(Project.id).filter(Project.is_active == True).all()]
        if client_factory is None:
            if not settings.global_gitlab_token:
                raise RuntimeError("全局 GitLab Token 未配置")
            token = security_service.decrypt(settings.global_gitlab_token)
            if not token:
                raise RuntimeError("全局 GitLab Token 未配置")
            def client_factory(project):
                return GitLabClient(source_url, token)

    def collect_one(project_id):
        # 每个工作线程独立拥有 Session 和 GitLab 客户端。
        with session_factory() as db:
            project = db.get(Project, project_id)
            if not project or not project.is_active:
                return None
            project_source = global_gitlab_url(source_url, project.gitlab_url)
            service = GitChangeSnapshotService(db, client_factory, project_source)
            try:
                with service.open_project(project, target_date) as client:
                    return client.cache_hit, len(client.payload["commits"])
            except GitProjectUnavailable:
                # 项目已删除/无权限：不是本次采集故障，单独计数
                return "unavailable"

    summary = {"target_date": target_date.isoformat(), "projects_total": len(project_ids),
               "projects_success": 0, "projects_failed": 0, "projects_skipped": 0,
               "projects_unavailable": 0, "projects_collected": 0, "projects_reused": 0,
               "commits_total": 0}
    logger.info(f"Git 快照预采集开始 date={target_date}, projects={len(project_ids)}, workers={workers}")
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="git-snapshot") as pool:
        futures = {pool.submit(collect_one, pid): pid for pid in project_ids}
        for future in as_completed(futures):
            try:
                result = future.result()
                if result is None:
                    summary["projects_skipped"] += 1
                    continue
                if result == "unavailable":
                    summary["projects_unavailable"] += 1
                    continue
                cache_hit, commits = result
                summary["projects_success"] += 1
                summary["projects_reused" if cache_hit else "projects_collected"] += 1
                summary["commits_total"] += commits
            except Exception as exc:
                summary["projects_failed"] += 1
                logger.error(f"Git 快照预采集失败 project={futures[future]}, date={target_date}, error={type(exc).__name__}")
    summary["elapsed_seconds"] = round(monotonic() - started, 2)
    logger.info(f"Git 快照预采集完成: {summary}")
    return summary


def run_git_snapshot_collection():
    try:
        return collect_git_snapshots()
    except Exception as exc:
        logger.error(f"Git 快照采集任务失败: {type(exc).__name__}")


def run_git_snapshot_cleanup():
    with SessionLocal() as db:
        settings = db.query(Settings).first()
        if not settings or not settings.git_snapshot_cleanup_enabled:
            return
        try:
            service = GitChangeSnapshotService(db, None, settings.global_gitlab_url or "")
            deleted = service.cleanup(business_today(), settings.git_snapshot_retention_days)
            logger.info(f"Git 快照清理完成: deleted={deleted}, retention_days={settings.git_snapshot_retention_days}")
            return deleted
        except Exception as exc:
            db.rollback()
            logger.error(f"Git 快照清理任务失败: {type(exc).__name__}")
