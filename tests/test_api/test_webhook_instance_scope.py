"""Webhook 与项目地址的实例边界校验。"""
import os
import tempfile
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base, get_db
from app.main import app
from app.models import Settings
from app.security import security_service


@pytest.fixture
def db_engine():
    fd, path = tempfile.mkstemp(suffix=".db")
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(bind=engine)
    yield engine
    engine.dispose()
    os.close(fd)
    os.unlink(path)


@pytest.fixture
def db_session(db_engine):
    session = sessionmaker(bind=db_engine)()
    yield session
    session.close()


@pytest.fixture
def client(db_session, monkeypatch):
    """webhook 入口自建 SessionLocal，需替换为测试会话。"""
    import app.api.webhook as webhook_module

    class _NoCloseSession:
        def __init__(self, session):
            self._session = session

        def __getattr__(self, name):
            return getattr(self._session, name)

        def close(self):
            pass

    monkeypatch.setattr(webhook_module, "SessionLocal", lambda: _NoCloseSession(db_session))
    app.dependency_overrides[get_db] = lambda: db_session
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def webhook_settings(db_session):
    row = Settings(
        global_gitlab_url="https://gitlab.example",
        global_gitlab_token=security_service.encrypt("global-token"),
        webhook_enabled=True,
    )
    db_session.add(row)
    db_session.commit()
    return row


def _payload(homepage="https://gitlab.example"):
    return {"object_kind": "push", "repository": {"homepage": homepage}}


def test_webhook_rejects_untrusted_instance_even_with_token(client, webhook_settings):
    """带 X-Gitlab-Token 头时也必须校验目标实例，避免成为出站请求跳板。"""
    resp = client.post(
        "/review/webhook",
        json=_payload("https://evil.example"),
        headers={"X-Gitlab-Token": "attacker-token", "X-Gitlab-Instance": "https://evil.example"},
    )
    assert resp.status_code == 400
    assert "不一致" in resp.json()["error"]


def test_webhook_accepts_configured_instance(client, webhook_settings):
    calls = []
    with patch("app.api.webhook.handle_push_event", lambda data, token, url: calls.append(url)):
        resp = client.post(
            "/review/webhook",
            json=_payload(),
            headers={"X-Gitlab-Token": "configured-token"},
        )
    assert resp.status_code == 200
    assert calls == ["https://gitlab.example"]


def test_project_gitlab_url_must_match_global_instance(db_session, webhook_settings):
    from app.api.projects import _ensure_gitlab_url_trusted

    _ensure_gitlab_url_trusted(db_session, None)
    _ensure_gitlab_url_trusted(db_session, "https://gitlab.example/")

    with pytest.raises(HTTPException) as exc:
        _ensure_gitlab_url_trusted(db_session, "https://other.example")
    assert exc.value.status_code == 400


def test_scheme_mismatch_is_rejected(db_session, webhook_settings):
    """http 与 https 视为不同实例，避免明文传输 Token。"""
    from app.services.gitlab_client import global_gitlab_url

    with pytest.raises(ValueError):
        global_gitlab_url(webhook_settings.global_gitlab_url, "http://gitlab.example")
