# Git 变更快照 Implementation Plan

> 执行方式：主代理逐项实现；子代理只探索与独立审查。用户已明确要求在当前仓库调整代码。

**Goal:** 00:00 同步、01:00 并发采集、03:00 日报和05:00能效复用原始快照，历史缺失自动补采，默认保留7天。

**Architecture:** 每项目日期保存原始JSON快照，严格采集后短事务原子发布；统一服务提供只读GitLab兼容视图，既有聚合口径继续使用。限量并发采集使用独立Session；同一数据采集与清理共用生命周期锁。

**Tech Stack:** Python、SQLAlchemy、python-gitlab、APScheduler、pytest。

**验证结果:** 新增25项测试；最终416项回归通过。另4项失败已在修改前的HEAD副本独立复现，保留既有问题。Python编译、设置模板解析与git diff检查通过。未运行生产GitLab采集或重启服务。

## 全局约束

- 不修改生产凭据，不在测试中联网或调用LLM。
- 业务日期使用上海时区；历史结果只在显式重算时变更。
- 保留天数正整数；并发默认4、范围1–16；采集状态不能把异常当空数据。
- 修改范围仅共享采集、相关配置调度和消费入口。

## Task 1: 持久化采集、复用及清理

Files: 新增 `app/models/git_change_snapshot.py`、`app/services/git_change_snapshot.py`；修改 `app/models/__init__.py`、`app/services/gitlab_client.py`；测试 `tests/test_services/test_git_change_snapshot.py`。

接口：`GitChangeSnapshotService(db, client_factory, source_url)`；`open_project(project, target_date)` 返回上下文管理的只读客户端；`cleanup(today, retention_days)` 返回删除数。

- [x] 先写测试：双分支相同SHA只抓一个diff、重复open不联网、失败不发布完整快照、有效空快照复用、7天边界及在用保护、午夜边界。
- [x] 运行 `venv/Scripts/python.exe -m pytest tests/test_services/test_git_change_snapshot.py -q -p no:cacheprovider`，确认缺少功能失败。
- [x] 实现元数据/JSON模型、严格GitLab读取、锁/状态发布、只读适配和清理。
- [x] 运行上述测试并通过。

```python
with service.open_project(project, date(2026, 11, 30)) as client:
    commits = client.get_commits(project.project_id, ref_name="main")
    assert len(commits) == 1
assert service.cleanup(date(2026, 12, 1), 7) == 0
```

## Task 2: 日报与能效消费快照

Files: `app/services/task_executor.py`、`app/services/efficiency_aggregator.py`、`app/main.py`、`app/api/tasks.py`、`scripts/backfill_efficiency.py`；新增消费集成测试。

- [x] 用真实测试数据库和替身GitLab验证先日报后能效及重算只采一次；坏项目阻止能效部分写入。
- [x] 运行失败测试。
- [x] 日报执行器使用context固定本次快照；能效先确保全部项目快照就绪再聚合/LLM；补算自动复用。确保任务入口传播失败状态。
- [x] 运行消费测试及既有能效、任务、API回归。

```python
assert aggregator.aggregate(day)["authors_total"] == 1
assert aggregator.aggregate(day, only_emails={"a@example.com"})["authors_total"] == 1
assert fake.diff_calls == 1
```

## Task 3: 限量并发、设置和任务调度

Files: `app/models/settings.py`、`app/schemas/settings.py`、`app/templates/settings.html`、`app/database.py`、`app/services/scheduler.py`、`app/services/git_snapshot_jobs.py`、`app/main.py`、`app/api/settings.py`。

- [x] 写配置校验、首次迁移幂等、并发独立Session、任务注册及总开关撤销测试。
- [x] 运行失败测试。
- [x] 新增采集/清理配置与UI；默认00/01/03/05/06，首次升级调整旧设置且不重置后续修改；每日任务max_instances=1。
- [x] 启动与配置更新共用任务注册逻辑；后台采集独立限量线程池，完成摘要含耗时/失败。
- [x] 运行调度和配置测试。

```python
with pytest.raises(ValueError):
    SettingsUpdate(git_snapshot_retention_days=0)
assert summary["projects_success"] == 2
assert summary["projects_failed"] == 0
```

## Task 4: 核验与文档

- [x] 更新README，说明数据范围、历史补采、保留边界、时区和并发调整。
- [x] 运行全部相关测试、Python编译和git diff检查；记录既有不相关失败。
- [x] 交给独立探子审查竞态、失败传播和调度接入，主代理修正并重跑必要测试。
- [x] 交付修改和验证结果，不自动部署或提交其他人的文件。
