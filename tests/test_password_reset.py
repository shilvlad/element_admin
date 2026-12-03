from html import unescape
import re

import httpx
import pytest
from argon2 import PasswordHasher

from app.config import settings
from app.db import AuditLog, SessionLocal


@pytest.fixture
def admin(client, monkeypatch):
    monkeypatch.setattr(settings, 'admin_password_hash', PasswordHasher().hash('admin-test'))
    client.post('/login', data={'username': settings.admin_username, 'password': 'admin-test'}, follow_redirects=False)
    return client


@pytest.fixture
def synapse(monkeypatch):
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        if method == 'GET':
            return httpx.Response(200, json={'users': [{'name': '@tester:example.invalid', 'displayname': 'Tester', 'deactivated': False}]})
        return httpx.Response(200, json={})
    monkeypatch.setattr('app.matrix.httpx.request', request)
    return calls


def test_reset_from_rendered_button(admin, synapse):
    response = admin.get('/users')
    action = next(action for action, body in re.findall(r'<form[^>]+action="([^"]+)"[^>]*>(.*?)</form>', response.text, re.S) if 'Сбросить пароль' in body)
    response = admin.post(unescape(action))
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert '/password-link/open#' in response.text
    assert all(method == 'GET' for method, _, _ in synapse)
    with SessionLocal() as db:
        log = db.query(AuditLog).filter_by(action='PASSWORD_LINK_CREATED').one()
        assert log.target == '@tester:example.invalid'


def test_old_button_url_still_works(admin, synapse):
    assert admin.post('/users/@tester:example.invalid/reset_password').status_code == 200
    assert synapse and all(call[0] == 'GET' for call in synapse)


@pytest.mark.parametrize('suffix', ['password', 'reset_password'])
def test_reset_requires_admin(client, synapse, suffix):
    response = client.post('/users/@tester:example.invalid/' + suffix, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'] == '/login'
    assert not synapse


@pytest.mark.parametrize('status', [400, 403, 404, 500])
def test_failed_reset_does_not_report_success_or_expose_secrets(admin, monkeypatch, status):
    secret = 'temporary-test-password'
    monkeypatch.setattr('app.main.generate_password', lambda: secret)
    monkeypatch.setattr('app.matrix.httpx.request', lambda *args, **kwargs:
                        httpx.Response(status, json={'error': secret}))
    response = admin.post('/users/@tester:example.invalid/password')
    assert response.status_code == 502
    assert secret not in response.text
    assert 'Пароль сброшен' not in response.text
    assert 'Временный пароль' not in response.text
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(action='RESET_PASSWORD').count() == 0


def test_connection_failure_is_shown_without_password(admin, monkeypatch):
    def unavailable(*args, **kwargs):
        raise httpx.ConnectError('unavailable')
    monkeypatch.setattr('app.matrix.httpx.request', unavailable)
    response = admin.post('/users/@tester:example.invalid/password')
    assert response.status_code == 502
    assert 'Не удалось получить профиль' in response.text
    assert 'Временный пароль' not in response.text
