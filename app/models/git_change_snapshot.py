from sqlalchemy import Column, Date, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint

from app.models.base import BaseModel


class GitChangeSnapshot(BaseModel):
    """一个项目在一个业务日的原始 Git 输入；分析结果另行保存。"""
    __tablename__ = "git_change_snapshots"
    __table_args__ = (UniqueConstraint(
        "source_url", "project_id", "gitlab_project_id", "stat_date", "format_version",
        name="uq_git_snapshot_scope",
    ),)

    source_url = Column(String(500), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    gitlab_project_id = Column(Integer, nullable=False)
    stat_date = Column(Date, nullable=False, index=True)
    format_version = Column(Integer, nullable=False, default=1)
    status = Column(String(20), nullable=False, default="running")
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    branches_count = Column(Integer, nullable=False, default=0)
    commits_count = Column(Integer, nullable=False, default=0)
    incomplete_count = Column(Integer, nullable=False, default=0, comment="含被 GitLab 标记为不完整 diff 的提交数")
    payload = Column(Text, nullable=True)
    error = Column(Text, nullable=True)
