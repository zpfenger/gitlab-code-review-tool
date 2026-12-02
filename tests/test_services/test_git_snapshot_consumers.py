from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import gitlab.exceptions
import pytest

from app.models import EmployeeEfficiencyDaily, Project, Settings
from app.services.code_reviewer import CodeReviewer
from app.services.efficiency_aggregator import EfficiencyAggregator
from app.services.gitlab_client import GitLabClient
from app.services.report_merger import ReportMerger
from app.services.stats_generator import StatsGenerator
from app.services.task_executor import TaskExecutor
from tests.test_services.test_git_change_snapshot import FakeGitLab


def test_strict_gitlab_reads_raise_instead_of_returning_empty():
    with patch("app.services.gitlab_client.gitlab.Gitlab"):
        client = GitLabClient("https://gitlab.example", "test")
    client.client.projects.get.side_effect = gitlab.exceptions.GitlabGetError("not found", 404)
    for method, args in [(client.get_branches, (1,)), (client.get_commits, (1,)), (client.get_commit_diff, (1, "abc"))]:
        with pytest.raises(gitlab.exceptions.GitlabGetError):
            method(*args, strict=True)


@pytest.mark.asyncio
async def test_daily_review_efficiency_and_recompute_share_one_snapshot(db_session, tmp_path):
    project = Project(name="demo", project_id=121, is_active=True)
    db_session.add_all([project, Settings(global_gitlab_url="https://gitlab.example")])
    db_session.commit()
    fake = FakeGitLab()
    fake.gitlab_url = "https://gitlab.example"
    reviewer = MagicMock(spec=CodeReviewer)
    reviewer.review_commit = AsyncMock(return_value="# report")
    executor = TaskExecutor(fake, reviewer, StatsGenerator(), ReportMerger(),
                            report_output_dir=str(tmp_path), db=db_session)
    result = await executor.run_daily_review(121, "demo", target_date=date(2026, 11, 30))
    assert result["status"] == "success"
    assert result["commits_processed"] == 1
    assert result["reports_generated"] == 1

    aggregator = EfficiencyAggregator(db_session, lambda p: fake, {})
    def store_author(email, data, day):
        assert data["additions"] == 1
        assert data["deletions"] == 1
        assert data["commits"] == ["abc"]
    aggregator._upsert_author = store_author  # External LLM is outside this input contract.
    assert aggregator.aggregate(date(2026, 11, 30))["authors_success"] == 1
    assert aggregator.aggregate(date(2026, 11, 30), only_emails={"a@example.com"})["authors_success"] == 1
    assert fake.branch_calls == 1
    assert fake.diff_calls == 1


def test_incomplete_project_prevents_partial_efficiency_write(db_session):
    projects = [Project(name="good", project_id=1), Project(name="bad", project_id=2)]
    db_session.add_all(projects)
    db_session.commit()
    aggregator = EfficiencyAggregator(db_session, lambda p: FakeGitLab(fail=p.project_id == 2), {})
    with pytest.raises(RuntimeError, match="unavailable"):
        aggregator.aggregate(date(2026, 11, 30))
    assert db_session.query(EmployeeEfficiencyDaily).count() == 0


def test_known_truncated_diff_does_not_block_efficiency(db_session):
    """单个大文件导致的已知截断只标记，不应让全员能效归零。"""
    from app.models import GitChangeSnapshot

    projects = [Project(name="normal", project_id=1), Project(name="large", project_id=2)]
    db_session.add_all(projects)
    db_session.commit()

    class TwoProjectFake(FakeGitLab):
        def get_commits(self, project_id, since=None, until=None, **kwargs):
            return [{"id": f"sha{project_id}", "author_name": "Alice", "author_email": "a@example.com",
                     "message": "fix", "parent_ids": [], "stats": {"additions": 1},
                     "committed_date": "2026-11-30T08:00:00+08:00"}]

        def get_commit_diff(self, project_id, sha, **kwargs):
            self.diff_calls += 1
            if project_id == 2:
                return [{"new_path": "huge.bin", "diff": "", "too_large": True}]
            return [{"new_path": "a.py", "old_path": "a.py", "diff": "+ok\n-old",
                     "new_file": False, "deleted_file": False, "renamed_file": False}]

    written = []
    aggregator = EfficiencyAggregator(db_session, lambda p: TwoProjectFake(), {})
    aggregator._upsert_author = lambda email, data, day: written.append(email)
    result = aggregator.aggregate(date(2026, 11, 30))

    assert result["authors_success"] == 1
    assert written == ["a@example.com"]
    snapshots = {row.gitlab_project_id: row for row in db_session.query(GitChangeSnapshot).all()}
    assert snapshots[2].status == "complete"
    assert snapshots[2].incomplete_count == 1
    assert snapshots[1].incomplete_count == 0


def test_scheduled_review_marks_snapshot_failure_as_failed(db_session, db_engine, monkeypatch):
    import app.main as main
    from app.models import TaskLog
    from app.security import security_service
    from sqlalchemy.orm import sessionmaker
    db_session.add_all([Project(name="demo", project_id=121), Settings(
        global_gitlab_url="https://gitlab.example", global_gitlab_token=security_service.encrypt("test"),
    )])
    db_session.commit()
    monkeypatch.setattr(main, "SessionLocal", sessionmaker(bind=db_engine))
    executor = MagicMock()
    executor.run_daily_review = AsyncMock(return_value={"status": "failed", "error": "input unavailable"})
    monkeypatch.setattr(main, "TaskExecutor", lambda **kw: executor)
    with patch("app.services.gitlab_client.GitLabClient"), patch("app.services.code_reviewer.CodeReviewer"):
        main.run_scheduled_task("daily")
    db_session.expire_all()
    row = db_session.query(TaskLog).one()
    assert row.status == "failed"
    assert "input unavailable" in row.error_message


def test_ready_projects_are_reviewed_before_waiting_projects(db_session, db_engine, monkeypatch):
    import app.main as main
    from app.models import GitChangeSnapshot
    from app.security import security_service
    from app.services.git_change_snapshot import business_today
    from datetime import timedelta
    from sqlalchemy.orm import sessionmaker
    slow = Project(name="slow", project_id=1)
    ready = Project(name="ready", project_id=2)
    db_session.add_all([slow, ready, Settings(global_gitlab_url="https://gitlab.example",
                                             global_gitlab_token=security_service.encrypt("test"))])
    db_session.commit()
    db_session.add(GitChangeSnapshot(project_id=ready.id, gitlab_project_id=2,
        source_url="https://gitlab.example", stat_date=business_today() - timedelta(days=1),
        format_version=1, status="complete", payload='{}'))
    db_session.commit()
    monkeypatch.setattr(main, "SessionLocal", sessionmaker(bind=db_engine))
    order = []
    def executor_factory(**kwargs):
        executor = MagicMock()
        async def run(**kw):
            order.append(kw["project_name"])
            return {"status": "success"}
        executor.run_daily_review = run
        return executor
    monkeypatch.setattr(main, "TaskExecutor", executor_factory)
    with patch("app.services.gitlab_client.GitLabClient"), patch("app.services.code_reviewer.CodeReviewer"):
        main.run_scheduled_task("daily")
    assert order == ["ready", "slow"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_review_waits_for_collection_before_closing_session(db_session, tmp_path, cancel_count):
    import asyncio
    from contextlib import contextmanager
    import threading
    from app.services.git_change_snapshot import GitChangeSnapshotService
    db_session.add(Project(name="demo", project_id=121))
    db_session.commit()
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    @contextmanager
    def pending(*args):
        started.set()
        release.wait(timeout=5)
        try:
            yield FakeGitLab(empty=True)
        finally:
            closed.set()
    fake = FakeGitLab()
    fake.gitlab_url = "https://gitlab.example"
    executor = TaskExecutor(fake, MagicMock(), StatsGenerator(), ReportMerger(),
                            report_output_dir=str(tmp_path), db=db_session)
    with patch.object(GitChangeSnapshotService, "open_project", pending):
        task = asyncio.create_task(executor.run_daily_review(121, "demo", target_date=date(2026, 11, 30)))
        assert await asyncio.to_thread(started.wait, 2)
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0)
        try:
            assert not task.done(), "must finish worker before caller can close shared session"
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert closed.is_set()


@pytest.mark.asyncio
async def test_cancel_returns_when_collection_exceeds_wait_limit(db_session, tmp_path, monkeypatch):
    """采集中途取消时不能被拖到采集结束，但收尾仍由采集线程完成。"""
    import asyncio
    import threading
    from contextlib import contextmanager
    from app.services import task_executor as te
    from app.services.git_change_snapshot import GitChangeSnapshotService

    db_session.add(Project(name="demo", project_id=121))
    db_session.commit()
    started, release, closed = threading.Event(), threading.Event(), threading.Event()

    @contextmanager
    def blocking(*args):
        started.set()
        release.wait(10)
        try:
            yield FakeGitLab()
        finally:
            closed.set()

    monkeypatch.setattr(te, "CANCEL_WAIT_SECONDS", 0.1)
    fake = FakeGitLab()
    fake.gitlab_url = "https://gitlab.example"
    executor = TaskExecutor(fake, MagicMock(), StatsGenerator(), ReportMerger(),
                            report_output_dir=str(tmp_path), db=db_session)
    with patch.object(GitChangeSnapshotService, "open_project", blocking):
        task = asyncio.create_task(executor.run_daily_review(121, "demo", target_date=date(2026, 11, 30)))
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        assert not closed.is_set(), "采集中不应关闭会话"
        release.set()
        assert await asyncio.to_thread(closed.wait, 2), "采集结束后必须由后台收尾"
    assert executor.is_running is False


def test_unavailable_project_does_not_block_efficiency(db_session):
    """一个项目被删除/无权限，不应让全员能效归零。"""
    projects = [Project(name="normal", project_id=1), Project(name="gone", project_id=2)]
    db_session.add_all(projects)
    db_session.commit()

    class Gone(Exception):
        response_code = 404

    class MixedFake(FakeGitLab):
        def get_branches(self, project_id, **kwargs):
            self.branch_calls += 1
            if project_id == 2:
                raise Gone("404 Project Not Found")
            return [{"name": "main"}]

        def get_commits(self, project_id, since=None, until=None, **kwargs):
            return [{"id": f"sha{project_id}", "author_name": "Alice", "author_email": "a@example.com",
                     "message": "fix", "parent_ids": [], "committed_date": "2026-11-30T08:00:00+08:00"}]

    written = []
    aggregator = EfficiencyAggregator(db_session, lambda p: MixedFake(), {})
    aggregator._upsert_author = lambda email, data, day: written.append(email)
    result = aggregator.aggregate(date(2026, 11, 30))

    assert written == ["a@example.com"]
    assert result["projects_skipped"] == ["gone"]


@pytest.mark.asyncio
async def test_daily_review_returns_skipped_for_unavailable_project(db_session, tmp_path):
    class Gone(Exception):
        response_code = 404

    db_session.add(Project(name="gone", project_id=121))
    db_session.commit()

    class UnavailableFake(FakeGitLab):
        def get_branches(self, project_id, **kwargs):
            raise Gone("404 Project Not Found")

    fake = UnavailableFake()
    fake.gitlab_url = "https://gitlab.example"
    executor = TaskExecutor(fake, MagicMock(), StatsGenerator(), ReportMerger(),
                            report_output_dir=str(tmp_path), db=db_session)
    result = await executor.run_daily_review(121, "gone", target_date=date(2026, 11, 30))

    assert result["status"] == "skipped"
    assert "不可访问" in result["error"]
