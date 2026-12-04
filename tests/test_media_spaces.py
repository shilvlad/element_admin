from unittest.mock import Mock

from test_registration import login


def test_media_summary_and_user_files(client, monkeypatch):
    login(client, monkeypatch)
    matrix = Mock()
    matrix.media_statistics.return_value = {"users": [
        {"user_id": "@alice:test", "media_count": 3, "media_length": 2048},
    ]}
    matrix.user_media.return_value = {"media": [
        {"media_id": "file1", "upload_name": "<file>", "media_length": 1024, "created_ts": 1000},
    ], "next_token": 50}
    monkeypatch.setattr("app.admin_views.MatrixClient", lambda: matrix)
    response = client.get("/media?days=30")
    assert response.status_code == 200
    assert "/users/%40alice%3Atest/media" in response.text
    assert "2.00 КиБ" in response.text
    assert matrix.media_statistics.call_args.args[0] > 0
    files = client.get("/users/%40alice%3Atest/media?cursor=20")
    matrix.user_media.assert_called_once_with("@alice:test", "20")
    assert "&lt;file&gt;" in files.text and "cursor=50" in files.text


def test_space_children_links_and_pagination(client, monkeypatch):
    assert client.get("/spaces/%21root%3Atest", follow_redirects=False).status_code == 303
    login(client, monkeypatch)
    matrix = Mock()
    matrix.get_room.return_value = {"room_type": "m.space", "name": "Root"}
    matrix.space_children.return_value = {"rooms": [
        {"room_id": "!root:test", "name": "Root"},
        {"room_id": "!nested:test", "room_type": "m.space", "name": "Nested"},
        {"room_id": "!room:test", "name": "Chat"},
    ], "next_batch": "opaque+token"}
    monkeypatch.setattr("app.admin_views.MatrixClient", lambda: matrix)
    response = client.get("/spaces/%21root%3Atest?cursor=first")
    assert response.status_code == 200
    assert "/rooms/%21room%3Atest" in response.text
    assert "/spaces/%21nested%3Atest" in response.text
    assert "cursor=opaque%2Btoken" in response.text
    matrix.space_children.assert_called_once_with("!root:test", "first")
