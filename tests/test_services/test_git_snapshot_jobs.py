from datetime import date, datetime, timezone
import importlib
import threading
from unittest.mock import patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import Project, Settings
from app.schemas.settings import SettingsUpdate
from app.services.scheduler import ReviewScheduler
from tests.test_services.test_git_change_snapshot import FakeGitLab


def jobs():
    return importlib.import_module("app.services.git_snapshot_jobs")


@pytest.mark.parametrize("kwargs", [
    {"git_snapshot_retention_days": 0}, {"git_snapshot_workers": 17},
    {"git_snapshot_schedule_time": "25:00"}, {"git_snapshot_cleanup_time": "01:75"},
])
def test_snapshot_settings_reject_invalid_values(kwargs):
    with pytest.raises(ValueError):
        SettingsUpdate(**kwargs)


def test_registration_uses_business_timezone_and_disables_old_jobs(db_session):
    settings = Settings(global_gitlab_url="https://gitlab.example")
    db_session.add(settings)
    db_session.commit()
    scheduler = ReviewScheduler()
    jobs().register_git_snapshot_jobs(scheduler, settings)
    collect = scheduler.scheduler.get_job("git_snapshot_collect")
    cleanup = scheduler.scheduler.get_job("git_snapshot_cleanup")
    after = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
    assert collect.trigger.get_next_fire_time(None, after).isoformat() == "2026-12-02T01:00:00+08:00"
    assert cleanup.trigger.get_next_fire_time(None, after).isoformat() == "2026-12-02T06:00:00+08:00"
    settings.scheduler_enabled = False
    jobs().register_git_snapshot_jobs(scheduler, settings)
    assert scheduler.scheduler.get_job("git_snapshot_collect") is None
    assert scheduler.scheduler.get_job("git_snapshot_cleanup") is None


def test_parallel_prefetch_uses_independent_sessions_and_reuses_snapshots(db_session, db_engine):
    db_session.add_all([Settings(global_gitlab_url="https://gitlab.example"),
                        Project(name="one", project_id=1), Project(name="two", project_id=2)])
    db_session.commit()
    factory = sessionmaker(bind=db_engine)
    barrier = threading.Barrier(2)
    clients = []
    guard = threading.Lock()
    def client_factory(project):
        barrier.wait(timeout=10)
        fake = FakeGitLab(empty=True)
        with guard:
            clients.append(fake)
        return fake
    result = jobs().collect_git_snapshots(date(2026, 11, 30), factory, client_factory)
    assert result["projects_success"] == 2
    assert result["projects_failed"] == 0
    assert result["projects_collected"] == 2
    result = jobs().collect_git_snapshots(date(2026, 11, 30), factory, client_factory)
    assert result["projects_reused"] == 2
    assert len(clients) == 2


def test_upgrade_schedule_is_applied_once_and_later_changes_survive(db_session):
    import app.database as database
    assert hasattr(database, "_initialize_git_snapshot_schedule"), "snapshot schedule migration missing"
    row = Settings(global_gitlab_url="https://gitlab.example", gitlab_sync_schedule_time="01:00")
    db_session.add(row)
    db_session.commit()
    database._initialize_git_snapshot_schedule(db_session.get_bind())
    db_session.expire_all()
    assert row.gitlab_sync_schedule_time == "00:00"
    assert row.daily_schedule_times == '["03:00"]'
    assert row.efficiency_daily_schedule_time == "05:00"
    row.gitlab_sync_schedule_time = "00:30"
    db_session.commit()
    database._initialize_git_snapshot_schedule(db_session.get_bind())
    db_session.expire_all()
    assert row.gitlab_sync_schedule_time == "00:30"


def test_upgrade_keeps_disabled_efficiency_job_disabled(db_session):
    """升级只调时间，不能替管理员打开原本关闭的能效任务。"""
    import app.database as database
    row = Settings(global_gitlab_url="https://gitlab.example", efficiency_daily_enabled=False)
    db_session.add(row)
    db_session.commit()
    database._initialize_git_snapshot_schedule(db_session.get_bind())
    db_session.expire_all()
    assert row.efficiency_daily_enabled is False
    assert row.efficiency_daily_schedule_time == "05:00"


def test_refresh_total_switch_removes_registered_jobs(db_session, monkeypatch):
    from app.api.settings import _refresh_scheduler
    import app.main as main
    row = Settings(global_gitlab_url="https://gitlab.example")
    db_session.add(row)
    db_session.commit()
    scheduler = ReviewScheduler()
    monkeypatch.setattr(main, "scheduler", scheduler)
    _refresh_scheduler(row)
    assert scheduler.scheduler.get_job("git_snapshot_collect") is not None
    assert scheduler.scheduler.get_job("daily_review") is not None
    row.scheduler_enabled = False
    _refresh_scheduler(row)
    assert scheduler.scheduler.get_jobs() == []


def test_legacy_schema_migration_adds_snapshot_storage_and_applies_schedule():
    from sqlalchemy import create_engine, inspect, text
    from app.database import Base, _initialize_git_snapshot_schedule
    from app.migration import run_migration
    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE settings (id INTEGER PRIMARY KEY, gitlab_sync_schedule_time VARCHAR(5), "
                          "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"))
        conn.execute(text("INSERT INTO settings VALUES (1, '01:00', '2026-11-30', '2026-11-30')"))
    run_migration(engine, Base.metadata)
    _initialize_git_snapshot_schedule(engine)
    assert inspect(engine).has_table("git_change_snapshots")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT gitlab_sync_schedule_time, git_snapshot_schedule_time, "
                                "git_snapshot_retention_days, git_snapshot_schedule_initialized FROM settings")).one()
        assert tuple(row) == ("00:00", "01:00", 7, 1)
    engine.dispose()


def test_global_instance_is_shared_by_prefetch_and_efficiency(db_session, db_engine):
    from app.models import GitChangeSnapshot
    from app.security import security_service
    from app.services.efficiency_aggregator import EfficiencyAggregator
    db_session.add_all([Settings(global_gitlab_url="https://global.example",
                                global_gitlab_token=security_service.encrypt("test")),
                        Project(name="custom", project_id=3, gitlab_url="https://GLOBAL.example:443/")])
    db_session.commit()
    sources = []
    def client(url, token):
        sources.append(url)
        return FakeGitLab(empty=True)
    with patch("app.services.git_snapshot_jobs.GitLabClient", side_effect=client):
        result = jobs().collect_git_snapshots(date(2026, 11, 30), sessionmaker(bind=db_engine))
    assert result["projects_success"] == 1
    assert sources == ["https://global.example"]
    assert db_session.query(GitChangeSnapshot).one().source_url == "https://global.example"
    def must_not_fetch(project):
        raise AssertionError("complete source snapshot must be reused")
    aggregator = EfficiencyAggregator(db_session, must_not_fetch, {})
    assert aggregator.aggregate(date(2026, 11, 30))["authors_total"] == 0

    project = db_session.query(Project).one()
    project.gitlab_url = "https://other.example"
    db_session.commit()
    with patch("app.services.git_snapshot_jobs.GitLabClient") as client:
        result = jobs().collect_git_snapshots(date(2026, 11, 30), sessionmaker(bind=db_engine))
    client.assert_not_called()
    assert result["projects_failed"] == 1
    with pytest.raises(ValueError, match="系统全局实例"):
        aggregator.aggregate(date(2026, 11, 30))


def test_legacy_schedule_migration_preserves_post_upgrade_customization(db_session, db_engine, monkeypatch):
    import app.database as database
    from sqlalchemy import text
    with db_engine.begin() as conn:
        conn.execute(text("ALTER TABLE settings ADD COLUMN schedule_times TEXT"))
        conn.execute(text("ALTER TABLE settings ADD COLUMN review_days INTEGER"))
    row = Settings(global_gitlab_url="https://gitlab.example", daily_schedule_times='["09:00"]',
                   daily_review_days=3, git_snapshot_schedule_initialized=True)
    db_session.add(row)
    db_session.commit()
    with db_engine.begin() as conn:
        conn.execute(text("UPDATE settings SET schedule_times='[\"01:00\"]', review_days=7"))
    monkeypatch.setattr(database, "engine", db_engine)
    database._migrate_schedule_data()
    db_session.expire_all()
    assert row.daily_schedule_times == '["09:00"]'
    assert row.daily_review_days == 3
