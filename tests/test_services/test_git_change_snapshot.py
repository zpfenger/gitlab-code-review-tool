from contextlib import contextmanager
from datetime import date
import importlib
import json

import pytest

from app.models import Project


class FakeGitLab:
    def __init__(self, fail=False, empty=False):
        self.fail = fail
        self.empty = empty
        self.diff_calls = 0
        self.branch_calls = 0
        self.ranges = []

    def get_branches(self, project_id, **kwargs):
        self.branch_calls += 1
        return [{"name": "main"}, {"name": "feature"}]

    def get_commits(self, project_id, since=None, until=None, **kwargs):
        self.ranges.append((since, until))
        if self.fail:
            raise RuntimeError("GitLab unavailable")
        if self.empty:
            return []
        return [{"id": "abc", "author_name": "Alice", "author_email": "a@example.com",
                 "message": "fix", "parent_ids": [], "stats": {"additions": 1},
                 "committed_date": "2026-11-30T08:00:00+08:00"}]

    def get_commit_diff(self, project_id, sha, **kwargs):
        self.diff_calls += 1
        return [{"new_path": "a.py", "old_path": "a.py", "diff": "+ok\n-old",
                 "new_file": False, "deleted_file": False, "renamed_file": False}]


@pytest.fixture
def project(db_session):
    row = Project(name="demo", project_id=121, is_active=True)
    db_session.add(row)
    db_session.commit()
    return row


def service(db_session, fake):
    cls = importlib.import_module("app.services.git_change_snapshot").GitChangeSnapshotService
    return cls(db_session, lambda project: fake, "https://gitlab.example")


def test_snapshot_deduplicates_diff_and_reuses_across_consumers(db_session, project):
    fake = FakeGitLab()
    snapshots = service(db_session, fake)
    for _ in range(2):
        with snapshots.open_project(project, date(2026, 11, 30)) as client:
            assert [b["name"] for b in client.get_branches(121)] == ["main", "feature"]
            assert client.get_commits(121, ref_name="feature")[0]["id"] == "abc"
            assert client.get_commit_diff(121, "abc")[0]["diff"] == "+ok\n-old"
    assert fake.diff_calls == 1
    assert fake.branch_calls == 1
    assert fake.ranges[0] == ("2026-11-29T16:00:00+00:00", "2026-11-30T16:00:00+00:00")


def test_failed_collection_is_not_reused_as_empty(db_session, project):
    fake = FakeGitLab(fail=True)
    snapshots = service(db_session, fake)
    with pytest.raises(RuntimeError, match="unavailable"):
        with snapshots.open_project(project, date(2026, 11, 30)):
            pass
    fake.fail = False
    with snapshots.open_project(project, date(2026, 11, 30)) as client:
        assert len(client.get_commits(121, ref_name="main")) == 1
    assert fake.branch_calls == 2


def test_valid_empty_day_does_not_repeat_git_requests(db_session, project):
    fake = FakeGitLab(empty=True)
    snapshots = service(db_session, fake)
    for _ in range(2):
        with snapshots.open_project(project, date(2026, 11, 30)) as client:
            assert client.get_commits(121, ref_name="main") == []
    assert fake.branch_calls == 1


def test_cleanup_keeps_seventh_day_and_protects_open_snapshot(db_session, project):
    fake = FakeGitLab(empty=True)
    snapshots = service(db_session, fake)
    with snapshots.open_project(project, date(2026, 11, 24)):
        pass
    with snapshots.open_project(project, date(2026, 11, 23)):
        assert snapshots.cleanup(date(2026, 12, 1), 7) == 0
    assert snapshots.cleanup(date(2026, 12, 1), 7) == 1
    with snapshots.open_project(project, date(2026, 11, 24)):
        pass
    assert fake.branch_calls == 2


def test_midnight_is_excluded_from_previous_day(db_session, project):
    fake = FakeGitLab()
    original = fake.get_commits
    def at_midnight(*args, **kwargs):
        return original(*args, **kwargs) + [{"id": "tomorrow", "committed_date": "2026-12-01T00:00:00+08:00"}]
    fake.get_commits = at_midnight
    snapshots = service(db_session, fake)
    with snapshots.open_project(project, date(2026, 11, 30)) as client:
        assert [c["id"] for c in client.get_commits(121, ref_name="main")] == ["abc"]


def test_known_incomplete_patch_is_published_with_flag(db_session, project):
    """GitLab 明确标记的截断不应阻断快照，但必须留下可查标记。"""
    fake = FakeGitLab()
    fake.get_commit_diff = lambda *a, **kw: [{"new_path": "large.py", "diff": "", "too_large": True}]
    snapshots = service(db_session, fake)
    with snapshots.open_project(project, date(2026, 11, 30)) as client:
        assert client.incomplete_commits == {"abc": "too_large"}
        assert client.get_commit_diff(121, "abc")[0]["new_path"] == "large.py"

    from app.models import GitChangeSnapshot
    row = db_session.query(GitChangeSnapshot).one()
    assert row.status == "complete"
    assert row.incomplete_count == 1
    assert json.loads(row.payload)["incomplete_commits"] == {"abc": "too_large"}


def test_invalid_diff_response_still_blocks_snapshot(db_session, project):
    """返回 None 属于无法判定的采集失败，仍应阻断，避免把失败当空变更。"""
    fake = FakeGitLab()
    fake.get_commit_diff = lambda *a, **kw: None
    snapshots = service(db_session, fake)
    with pytest.raises(RuntimeError, match="diff"):
        with snapshots.open_project(project, date(2026, 11, 30)):
            pass


def test_snapshot_storage_does_not_commit_callers_pending_changes(db_session, db_engine, project):
    from sqlalchemy.orm import Session
    project.name = "pending-edit"
    snapshots = service(db_session, FakeGitLab(empty=True))
    with snapshots.open_project(project, date(2026, 11, 30)):
        pass
    with Session(db_engine) as independent:
        assert independent.get(Project, project.id).name == "demo"


def test_unavailable_project_is_marked_not_failed(db_session, project):
    """项目被删除/无权限时标记 unavailable；不能当成采集故障。"""
    from app.models import GitChangeSnapshot
    from app.services.git_change_snapshot import GitProjectUnavailable

    class Gone(Exception):
        response_code = 404

    fake = FakeGitLab()
    fake.get_branches = lambda *a, **kw: (_ for _ in ()).throw(Gone("404 Project Not Found"))
    snapshots = service(db_session, fake)
    with pytest.raises(GitProjectUnavailable):
        with snapshots.open_project(project, date(2026, 11, 30)):
            pass

    row = db_session.query(GitChangeSnapshot).one()
    assert row.status == "unavailable"
    assert "不可访问" in row.error
