import time
from html import unescape
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from app.config import settings
from app.db import (SessionLocal, AuditLog, RegistrationRequest, RegistrationOperation,
                    RegistrationReservation, ManagedUser)
from app.main import app
from app.matrix import MatrixError
from app.security import encrypt_secret

UID = '@tester:example.invalid'
ROOM = '!room:example.invalid'


@pytest.fixture
def matrix(monkeypatch):
    m = Mock()
    m.get_user.return_value = {'name': UID, 'displayname': '<Tester>', 'admin': False,
                               'deactivated': False, 'threepids': []}
    m.list_users.return_value = {'users': [{'name': UID, 'last_seen_ts': int(time.time()*1000)},
                                         {'name': '@old:example.invalid', 'deactivated': True, 'last_seen_ts': 1}]}
    m.user_devices.return_value = {'devices': [{'device_id': 'ABC', 'display_name': '<Phone>',
                                               'last_seen_ip': '1.2.3.4', 'last_seen_ts': 1000}]}
    m.user_rooms.return_value = {'joined_rooms': [ROOM]}
    m.user_sessions.return_value = {'devices': {'ABC': {'sessions': [{'connections': [
        {'ip': '1.2.3.4', 'last_seen': 2000, 'user_agent': '<Client>'}]}]}}}
    m.list_rooms.return_value = {'rooms': [{'room_id': ROOM, 'name': '<Room>', 'joined_members': 1}],
                                'total_rooms': 2, 'next_batch': 'cursor/+next'}
    m.get_room.return_value = {'room_id': ROOM, 'name': '<Room>', 'encryption': 'm.megolm.v1.aes-sha2'}
    m.room_members.return_value = {'members': [UID]}
    m.room_media.return_value = {'local': ['mxc://example.invalid/one'], 'remote': ['mxc://remote/two']}
    m.media_info.side_effect = [{'media_info': {'media_length': 123}}, MatrixError('not cached', 404)]
    monkeypatch.setattr('app.main.MatrixClient', lambda: m)
    monkeypatch.setattr('app.admin_views.MatrixClient', lambda: m)
    monkeypatch.setattr('app.recovery.MatrixClient', lambda: m)
    return m


@pytest.fixture
def admin(client, matrix, monkeypatch):
    monkeypatch.setattr(settings, 'admin_password_hash', PasswordHasher().hash('admin-test'))
    client.post('/login', data={'username': settings.admin_username, 'password': 'admin-test'}, follow_redirects=False)
    return client


def req(status='CREATING', operation=None):
    with SessionLocal() as db:
        row = RegistrationRequest(username='tester', requester='user@example.com', status=status,
                                  password_enc=encrypt_secret('test-password'))
        db.add(row)
        db.flush()
        db.add(RegistrationReservation(username='tester', request_id=row.id))
        if operation is not None:
            db.add(RegistrationOperation(request_id=row.id, started_at=operation))
        db.commit()
        return row.id


def read_req(rid):
    with SessionLocal() as db:
        return db.get(RegistrationRequest, rid)


def test_user_card_contains_devices_rooms_and_audit(admin, matrix):
    with SessionLocal() as db:
        db.add(AuditLog(actor='admin', action='RESET_PASSWORD', target=UID))
        db.commit()
    response = admin.get('/users/' + quote(UID, safe='') + '/details')
    assert response.status_code == 200
    assert '&lt;Phone&gt;' in response.text and '&lt;Client&gt;' in response.text
    assert '1.2.3.4' in response.text and 'RESET_PASSWORD' in response.text
    assert ROOM in unescape(response.text)
    assert '01.01.1970' in response.text


def test_user_card_handles_partial_failure(admin, matrix):
    matrix.user_devices.side_effect = MatrixError('secret')
    response = admin.get('/users/' + UID + '/details')
    assert response.status_code == 200
    assert 'Не удалось получить устройства' in response.text
    assert 'secret' not in response.text


def test_dashboard_counts_synapse_and_local_operations(admin, matrix):
    req('PENDING')
    with SessionLocal() as db:
        db.add(AuditLog(actor='admin', action='APPROVE_ERROR', target='request:1'))
        db.commit()
    from app.status_checks import refresh_snapshot
    refresh_snapshot()
    response = admin.get('/')
    assert response.status_code == 200
    assert response.context['available'] is True
    assert response.context['total'] == 2
    assert response.context['deactivated'] == 1
    assert response.context['seen'] == 1
    assert response.context['statuses']['PENDING'] == 1
    assert response.context['errors'] == 1


def test_dashboard_outage_does_not_fake_zero_users(admin, matrix):
    matrix.list_users.side_effect = MatrixError('token-leak')
    from app.status_checks import refresh_snapshot
    refresh_snapshot()
    response = admin.get('/')
    assert response.status_code == 200
    assert response.context['total'] is None
    assert response.context['available'] is False
    assert 'token-leak' not in response.text


def test_rooms_list_details_and_invite(admin, matrix):
    response = admin.get('/rooms?q=Room&offset=next')
    assert response.status_code == 200
    matrix.list_rooms.assert_called_once_with(offset='next', search='Room')
    assert '&lt;Room&gt;' in response.text
    assert 'cursor%2F%2Bnext' in response.text
    response = admin.get('/rooms/' + quote(ROOM, safe=''))
    assert response.status_code == 200
    assert UID in unescape(response.text)
    response = admin.post('/rooms/' + ROOM + '/invite', data={'user_id': UID}, follow_redirects=False)
    assert response.status_code == 303
    matrix.invite_to_room.assert_called_once_with(ROOM, UID, settings.admin_username)
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(action='INVITE_USER').one().target == UID


def test_room_invite_failure_and_validation(admin, matrix):
    assert admin.post('/rooms/' + ROOM + '/invite', data={'user_id': 'bad'}).status_code == 400
    matrix.invite_to_room.side_effect = MatrixError('sensitive')
    response = admin.post('/rooms/' + ROOM + '/invite', data={'user_id': UID})
    assert response.status_code == 502
    assert 'sensitive' not in response.text


def test_media_reports_partial_sizes_honestly(admin, matrix):
    response = admin.get('/rooms/' + ROOM + '/media')
    assert response.status_code == 200
    assert response.context['size'] == 123
    assert response.context['known'] == 1
    assert response.context['total'] == 2
    assert 'Размер недоступен' in response.text
    assert 'не полный размер' in response.text


@pytest.mark.parametrize('path', ['/rooms', '/rooms/' + ROOM, '/rooms/' + ROOM + '/media',
                                  '/users/' + UID + '/details'])
def test_new_pages_require_login(client, matrix, path):
    assert client.get(path, follow_redirects=False).headers['location'] == '/login'
    matrix.get_user.assert_not_called()
    matrix.get_room.assert_not_called()


def test_recovery_existing_requires_confirmation_and_never_changes_remote_password(admin, matrix):
    rid = req()
    response = admin.post(f'/requests/{rid}/recover')
    assert response.status_code == 409
    assert read_req(rid).status == 'CREATING'
    response = admin.post(f'/requests/{rid}/recover', data={'confirm_existing': 'true'}, follow_redirects=False)
    assert response.status_code == 303
    row = read_req(rid)
    assert row.status == 'APPROVED' and row.password_enc is None
    matrix.create_user.assert_not_called()
    matrix.update_user.assert_not_called()
    with SessionLocal() as db:
        assert db.query(ManagedUser).one().user_id == UID
        assert db.query(AuditLog).filter_by(action='RECOVER_REGISTRATION').count() == 1


def test_recovery_absent_can_retry_but_outage_cannot_complete(admin, matrix):
    rid = req()
    matrix.get_user.side_effect = MatrixError('outage', 500)
    admin.post(f'/requests/{rid}/recover')
    assert read_req(rid).status == 'CREATING'
    assert read_req(rid).password_enc
    matrix.get_user.side_effect = MatrixError('absent', 404)
    admin.post(f'/requests/{rid}/recover')
    assert read_req(rid).status == 'ERROR'
    assert read_req(rid).password_enc
    assert 'Можно повторить' in read_req(rid).error_message


def test_recovery_will_not_interrupt_inflight_creation(admin, matrix):
    rid = req(operation=int(time.time()))
    assert admin.post(f'/requests/{rid}/recover', data={'confirm_existing': 'true'}).status_code == 409
    matrix.get_user.assert_not_called()
    assert read_req(rid).status == 'CREATING'


def test_recovery_after_lease_expired(admin, matrix):
    rid = req('RECOVERING', operation=int(time.time())-600)
    admin.post(f'/requests/{rid}/recover', data={'confirm_existing': 'true'})
    assert read_req(rid).status == 'APPROVED'


@pytest.mark.parametrize('has_email', [True, False])
def test_reset_queues_link_or_displays_it(admin, matrix, monkeypatch, has_email):
    from app.db import Delivery
    from app.security import decrypt_secret
    matrix.get_user.return_value = {'threepids': [
        {'medium': 'email', 'address': 'user@example.com'}
    ] if has_email else []}
    monkeypatch.setattr('app.password_links.MatrixClient', lambda: matrix)
    response = admin.post('/users/' + UID + '/password', data={'email': 'attacker@example.com'})
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store'
    assert ('/password-link/open#' in response.text) is not has_email
    matrix.reset_password.assert_not_called()
    with SessionLocal() as db:
        delivery = db.query(Delivery).filter_by(channel='password-link').one_or_none()
        assert bool(delivery) == has_email
        if has_email:
            assert delivery.recipient == 'user@example.com'
            assert '/password-link/open#' in decrypt_secret(delivery.payload_enc)


def test_recovery_does_not_claim_another_requests_username(admin, matrix):
    rid = req('ERROR')
    with SessionLocal() as db:
        db.get(RegistrationReservation, 'tester').request_id = rid + 1
        db.commit()
    assert admin.post(f'/requests/{rid}/recover', data={'confirm_existing': 'true'}).status_code == 409
    matrix.get_user.assert_not_called()


def test_recovery_never_recreates_record_without_saved_password(admin, matrix):
    rid = req('CREATED')
    with SessionLocal() as db:
        db.get(RegistrationRequest, rid).password_enc = None
        db.commit()
    matrix.get_user.side_effect = MatrixError('absent', 404)
    admin.post(f'/requests/{rid}/recover')
    row = read_req(rid)
    assert row.status == 'ERROR' and row.password_enc is None
    assert 'ручная проверка' in row.error_message
    matrix.create_user.assert_not_called()


def test_push_diagnostics_hides_keys_and_gateway_url(admin, matrix):
    matrix.user_pushers.return_value = {'pushers': [{
        'app_display_name': 'Element X', 'device_display_name': 'Phone',
        'kind': 'http', 'pushkey': 'private-pushkey',
        'data': {'url': 'https://push.example/secret-path?token=hidden-value'},
    }]}
    response = admin.get('/users/' + UID + '/details')
    assert response.status_code == 200
    assert 'Element X' in response.text and 'push.example' in response.text
    for secret in ('private-pushkey', 'secret-path', 'hidden-value'):
        assert secret not in response.text


def test_revoke_only_selected_device_after_confirmation(admin, matrix):
    matrix.user_devices.return_value = {'devices': [
        {'device_id': 'ABC', 'display_name': 'Phone'}, {'device_id': 'DEF', 'display_name': 'Laptop'},
    ]}
    url = '/users/' + UID + '/revoke-device'
    confirm = admin.post(url, data={'device_id': 'ABC'})
    assert confirm.status_code == 200 and 'Phone (ABC)' in confirm.text
    matrix.delete_device.assert_not_called()
    missing = admin.post(url, data={'device_id': 'other', 'confirmed': 'true'})
    assert missing.status_code == 404
    matrix.delete_device.assert_not_called()
    response = admin.post(url, data={'device_id': 'ABC', 'confirmed': 'true'}, follow_redirects=False)
    assert response.status_code == 303
    matrix.delete_device.assert_called_once_with(UID, 'ABC')
    with SessionLocal() as db:
        row = db.query(AuditLog).filter_by(action='DEVICE_REVOKED').one()
        assert row.target == UID and row.details == 'ABC'


def test_room_directory_changes_only_after_confirmation(admin, matrix):
    matrix.get_room.return_value = {'public': False, 'join_rules': 'public', 'joined_members': 3}
    path = '/rooms/' + ROOM + '/visibility'
    assert 'Опубликовать в каталоге' in admin.get('/rooms/' + ROOM).text
    response = admin.post(path, data={'visibility': 'public'})
    assert 'Подтвердить' in response.text
    matrix.set_room_directory_visibility.assert_not_called()
    response = admin.post(path, data={'visibility': 'public', 'confirmed': 'true'}, follow_redirects=False)
    assert response.status_code == 303
    matrix.set_room_directory_visibility.assert_called_once_with(ROOM, 'public')
    with SessionLocal() as db:
        row = db.query(AuditLog).filter_by(action='ROOM_DIRECTORY_VISIBILITY').one()
        assert row.target == ROOM and row.details == 'private → public'


def test_room_directory_denial_redacts_upstream_error(admin, matrix):
    matrix.get_room.return_value = {'public': True}
    matrix.set_room_directory_visibility.side_effect = MatrixError('token-secret', 403)
    response = admin.post('/rooms/' + ROOM + '/visibility', data={'visibility': 'private', 'confirmed': 'true'})
    assert response.status_code == 403
    assert 'token-secret' not in response.text
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(action='ROOM_DIRECTORY_VISIBILITY').count() == 0


def test_private_room_cannot_be_published(admin, matrix):
    matrix.get_room.return_value = {'public': False, 'join_rules': 'invite', 'joined_members': 2,
                                    'canonical_alias': '#small:example.invalid'}
    detail = admin.get('/rooms/' + ROOM)
    assert '<h1>#small:example.invalid</h1>' in detail.text
    assert 'Опубликовать в каталоге' not in detail.text
    response = admin.post('/rooms/' + ROOM + '/visibility',
                          data={'visibility': 'public', 'confirmed': 'true'})
    assert response.status_code == 403
    matrix.set_room_directory_visibility.assert_not_called()


def test_report_review_and_close(admin, matrix, monkeypatch):
    monkeypatch.setattr("app.reports.MatrixClient", lambda: matrix)
    row = {'id': 42, 'room_id': ROOM, 'event_id': '$event', 'reason': '<reason>', 'received_ts': 1000}
    matrix.event_reports.return_value = {'event_reports': [row]}
    matrix.event_report.return_value = row
    assert 'Жалоба №42' in admin.get('/reports?status=new').text
    page = admin.get('/reports/42')
    assert '&lt;reason&gt;' in page.text and 'matrix.to' in page.text
    for decision in ('review', 'close'):
        response = admin.post('/reports/42', data={'decision': decision, 'comment': 'Проверено'},
                              follow_redirects=False)
        assert response.status_code == 303
    assert 'Жалоба №42' not in admin.get('/reports?status=new').text
    assert 'Жалоба №42' in admin.get('/reports?status=reviewed').text
    assert admin.post('/reports/42', data={'decision': 'close', 'comment': 'Повтор'}).status_code == 409
    with SessionLocal() as db:
        assert db.query(AuditLog).filter_by(target='report:42').count() == 2


def test_report_assignment_and_handoff(admin, matrix, monkeypatch):
    from app.db import PanelAdmin

    monkeypatch.setattr("app.reports.MatrixClient", lambda: matrix)
    row = {'id': 42, 'room_id': ROOM, 'received_ts': 1000}
    matrix.event_reports.return_value = {'event_reports': [row]}
    matrix.event_report.return_value = row
    with SessionLocal() as db:
        db.add(PanelAdmin(username='moderator', role='moderator', password_hash='unused'))
        db.commit()
    assert 'Жалоба №42' in admin.get('/reports?owner=unassigned').text
    path = '/reports/42/assign'
    claim = {'assignee': settings.admin_username, 'assignment_id': 0}
    assert admin.post(path, data=claim, follow_redirects=False).status_code == 303
    assert admin.post(path, data=claim).status_code == 409
    assert 'Жалоба №42' in admin.get('/reports?owner=mine').text
    assert 'Жалоба №42' not in admin.get('/reports?owner=unassigned').text
    with SessionLocal() as db:
        assignment = db.query(AuditLog).filter_by(action='REPORT_ASSIGNED').one()
        assert assignment.actor == settings.admin_username
        revision = assignment.id
    assert admin.post(path, data={'assignee': 'invalid', 'assignment_id': revision}).status_code == 400
    page = admin.post(path, data={'assignee': 'moderator', 'assignment_id': revision})
    assert 'Ответственный: moderator' in page.text
    assert 'Назначен ответственный' in page.text
    assert 'Жалоба №42' not in admin.get('/reports?owner=mine').text


def test_federation_checks_delegation_and_does_not_follow_other_hosts(monkeypatch):
    from app.federation import federation_checks

    monkeypatch.setattr(settings, "matrix_server_name", "matrix.example.com")
    monkeypatch.setattr(settings, "matrix_homeserver", "https://chat.example.com")
    request = Mock(side_effect=[
        (200, {"m.server": "chat.example.com:443"}),
        (200, {"server": {"name": "Synapse", "version": "1.164.2"}}),
    ])
    monkeypatch.setattr("app.federation.https_json", request)
    assert federation_checks()[-1] == ("Federation API", "TLS OK · Synapse 1.164.2")
    request.assert_called_with("chat.example.com", 443, "/_matrix/federation/v1/version")
    request.reset_mock(side_effect=True)
    request.return_value = (200, {"m.server": "other.example.com:443"})
    assert "запрос не выполнялся" in federation_checks()[-1][1]
    request.assert_called_once_with("matrix.example.com", 443, "/.well-known/matrix/server")


def test_telegram_pilot_stores_parameters_and_checks_bridge_state(admin, matrix, monkeypatch):
    monkeypatch.setattr("app.telegram_bridge.MatrixClient", lambda: matrix)
    matrix.get_room.return_value = {"room_id": ROOM}
    bot = f"@telegrambot:{settings.matrix_server_name}"
    data = {"room_id": ROOM, "group_id": "channel:123", "bot_username": "telegrambot"}
    assert admin.post("/settings/telegram", data={**data, "room_id": settings.global_room_id}).status_code == 400
    assert admin.post("/settings/telegram", data={**data, "group_id": "user:123"}).status_code == 400
    page = admin.post("/settings/telegram", data=data)
    assert "!tg bridge channel:123" in page.text
    matrix.room_state.assert_not_called()
    event = {"type": "m.bridge", "sender": "@other:example.invalid",
             "content": {"channel": {"id": "channel:123"}}}
    matrix.room_state.return_value = [event]
    assert "пока не видна" in admin.get("/settings/telegram?check=true").text
    event["sender"] = bot
    assert "Привязка видна в Matrix" in admin.get("/settings/telegram?check=true").text
    matrix.invite_to_room.assert_not_called()
