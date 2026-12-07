import base64
import json
from types import SimpleNamespace

from firebase_admin import messaging

from app.models.user import User
from app.services.fcm_service import FcmPushService
from app.services.notification_service import NotificationService


class _FakeUserQuery:
    def __init__(self, first_row=None, all_rows=None, error=None):
        self._first_row = first_row
        self._all_rows = all_rows or []
        self._error = error

    def filter_by(self, **_kwargs):
        return self

    def filter(self, *_args):
        return self

    def with_entities(self, *_args):
        return self

    def distinct(self):
        return self

    def first(self):
        if self._error is not None:
            raise self._error
        return self._first_row

    def all(self):
        if self._error is not None:
            raise self._error
        return list(self._all_rows)


def test_parse_credentials_json_formats():
    sample = {"type": "service_account", "project_id": "houseprice-test"}
    raw_json = json.dumps(sample)
    b64_json = base64.b64encode(raw_json.encode("utf-8")).decode("ascii")

    assert FcmPushService._parse_credentials_json(raw_json) == sample
    assert FcmPushService._parse_credentials_json(b64_json) == sample
    assert FcmPushService._parse_credentials_json("not-json-or-base64") is None
    assert FcmPushService._parse_credentials_json("") is None


def test_is_enabled_respects_testing_flag_and_force(app):
    with app.app_context():
        assert app.config["TESTING"] is True
        assert FcmPushService._is_enabled() is False
        assert FcmPushService._is_enabled(force=True) is True

        app.config["TESTING"] = False
        app.config["FCM_ENABLED"] = False
        assert FcmPushService._is_enabled() is False

        app.config["FCM_ENABLED"] = True
        assert FcmPushService._is_enabled() is True


def test_stringify_data_defaults_route_and_filters_none():
    assert FcmPushService._stringify_data(None) == {"route": "/notification"}
    assert FcmPushService._stringify_data(
        {"type": "SYSTEM", "count": 3, "empty": None}
    ) == {
        "type": "SYSTEM",
        "count": "3",
        "route": "/notification",
    }
    assert FcmPushService._stringify_data({"route": "/custom", "id": 42}) == {
        "route": "/custom",
        "id": "42",
    }


def test_send_to_token_blank_success_and_unregistered(monkeypatch):
    assert FcmPushService.send_to_token("   ", "Judul", "Pesan") == (False, False)

    monkeypatch.setattr(
        FcmPushService,
        "_ensure_initialized",
        classmethod(lambda cls, force=False: True),
    )

    captured_messages = []

    def fake_send(msg):
        captured_messages.append(msg)
        return "projects/houseprice-test/messages/1"

    monkeypatch.setattr(messaging, "send", fake_send)

    ok, unregistered = FcmPushService.send_to_token(
        "token-valid-123",
        "Estimasi Baru",
        "Harga rumah Anda siap dilihat.",
        {"type": "SYSTEM", "notification_id": 99},
    )
    assert (ok, unregistered) == (True, False)
    assert len(captured_messages) == 1
    assert captured_messages[0].token == "token-valid-123"
    assert captured_messages[0].data["route"] == "/notification"
    assert captured_messages[0].data["notification_id"] == "99"

    def fake_send_unregistered(_msg):
        raise messaging.UnregisteredError("Token expired")

    monkeypatch.setattr(messaging, "send", fake_send_unregistered)
    ok_stale, is_stale = FcmPushService.send_to_token(
        "token-stale-123",
        "Estimasi Baru",
        "Body",
    )
    assert (ok_stale, is_stale) == (False, True)


def test_send_to_tokens_deduplicates_chunks_over_500_and_collects_unregistered(monkeypatch):
    monkeypatch.setattr(
        FcmPushService,
        "_ensure_initialized",
        classmethod(lambda cls, force=False: True),
    )

    batches = []

    def fake_send_each_for_multicast(multicast_msg):
        batches.append(list(multicast_msg.tokens))
        responses = []
        success_count = 0
        failure_count = 0
        for token in multicast_msg.tokens:
            if token in {"tok-0", "tok-501"}:
                failure_count += 1
                responses.append(
                    SimpleNamespace(
                        success=False,
                        exception=messaging.UnregisteredError("stale"),
                    )
                )
            else:
                success_count += 1
                responses.append(SimpleNamespace(success=True, exception=None))
        return SimpleNamespace(
            success_count=success_count,
            failure_count=failure_count,
            responses=responses,
        )

    monkeypatch.setattr(
        messaging, "send_each_for_multicast", fake_send_each_for_multicast
    )

    tokens = [f"tok-{i}" for i in range(502)] + ["tok-0", "  ", "tok-10"]
    summary = FcmPushService.send_to_tokens(
        tokens=tokens,
        title="Broadcast Pasar",
        body="Laporan kuartal tersedia.",
        data={"type": "MARKET_TREND"},
    )

    assert len(batches) == 2
    assert len(batches[0]) == 500
    assert len(batches[1]) == 2
    assert summary["sent"] == 500
    assert summary["failed"] == 2
    assert summary["unregistered_tokens"] == ["tok-0", "tok-501"]


def test_notification_service_dispatch_user_and_broadcast_without_db(app, monkeypatch):
    recorded_user_calls = []
    cleared_tokens = []

    def fake_send_to_token(**kwargs):
        recorded_user_calls.append(kwargs)
        return False, True

    monkeypatch.setattr(
        NotificationService,
        "_clear_unregistered_tokens",
        staticmethod(lambda tokens: cleared_tokens.extend(tokens)),
    )
    monkeypatch.setattr(
        FcmPushService,
        "send_to_token",
        staticmethod(fake_send_to_token),
    )

    with app.app_context():
        monkeypatch.setattr(
            User,
            "query",
            _FakeUserQuery(first_row=SimpleNamespace(fcm_token="user-tok-1")),
        )
        sent = NotificationService.dispatch_push_to_user(
            user_id="user-1",
            title="Selamat Datang",
            message="Akun aktif.",
            notif_type="system",
            notification_id="notif-9",
        )
        assert sent is False
        assert len(recorded_user_calls) == 1
        assert recorded_user_calls[0]["data"] == {
            "type": "SYSTEM",
            "route": "/notification",
            "notification_id": "notif-9",
        }
        assert cleared_tokens == ["user-tok-1"]

        cleared_tokens.clear()
        broadcast_calls = []

        def fake_send_to_tokens(**kwargs):
            broadcast_calls.append(kwargs)
            return {
                "sent": 1,
                "failed": 1,
                "unregistered_tokens": ["stale-bcast"],
            }

        monkeypatch.setattr(
            FcmPushService,
            "send_to_tokens",
            staticmethod(fake_send_to_tokens),
        )
        monkeypatch.setattr(
            User,
            "query",
            _FakeUserQuery(
                all_rows=[
                    SimpleNamespace(fcm_token="ok-bcast"),
                    SimpleNamespace(fcm_token="stale-bcast"),
                ]
            ),
        )
        bcast_sent = NotificationService.dispatch_push_broadcast(
            title="Update Harga",
            message="Statistik Q4 dirilis.",
            notif_type="MARKET_TREND",
        )
        assert bcast_sent == 1
        assert broadcast_calls[0]["tokens"] == ["ok-bcast", "stale-bcast"]
        assert broadcast_calls[0]["data"] == {
            "type": "MARKET_TREND",
            "route": "/notification",
        }
        assert cleared_tokens == ["stale-bcast"]

        monkeypatch.setattr(
            User, "query", _FakeUserQuery(error=RuntimeError("db down"))
        )
        assert NotificationService.dispatch_push_to_user("u1", "T", "M") is False
        assert NotificationService.dispatch_push_broadcast("T", "M") == 0
