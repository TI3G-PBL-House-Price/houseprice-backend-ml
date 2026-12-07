import base64
import json
import logging
import os
import threading
from typing import Any

from flask import current_app, has_app_context

logger = logging.getLogger(__name__)


class FcmPushService:
    """Layanan terpusat untuk mengirim push notification Android via Firebase Admin SDK (FCM v1)."""

    CHANNEL_ID = "houseprice_high_importance"
    MAX_MULTICAST_TOKENS = 500

    _init_lock = threading.Lock()
    _app_initialized = False
    _init_attempted = False

    @classmethod
    def reset_state(cls) -> None:
        """Reset state internal (terutama untuk pengujian unit)."""
        with cls._init_lock:
            cls._app_initialized = False
            cls._init_attempted = False

    @classmethod
    def _is_enabled(cls, force: bool = False) -> bool:
        if force:
            return True
        if has_app_context():
            if current_app.config.get("TESTING", False):
                return False
            return bool(current_app.config.get("FCM_ENABLED", True))
        return os.getenv("FCM_ENABLED", "true").strip().lower() in ("true", "1", "yes")

    @staticmethod
    def _parse_credentials_json(raw_value: str) -> dict[str, Any] | None:
        cleaned = (raw_value or "").strip()
        if not cleaned:
            return None

        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass

        try:
            decoded = base64.b64decode(cleaned, validate=True).decode("utf-8")
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            logger.warning("FIREBASE_CREDENTIALS_JSON tidak valid (bukan JSON atau Base64 JSON).")
        return None

    @staticmethod
    def _resolve_credentials_path(raw_path: str) -> str:
        cleaned = (raw_path or "").strip()
        if not cleaned:
            return ""
        if os.path.isabs(cleaned):
            return cleaned
        if has_app_context():
            project_root = os.path.dirname(current_app.root_path)
            candidate = os.path.abspath(os.path.join(project_root, cleaned))
            if os.path.exists(candidate):
                return candidate
        return os.path.abspath(cleaned)

    @classmethod
    def _ensure_initialized(cls, force: bool = False) -> bool:
        if not cls._is_enabled(force=force):
            return False

        with cls._init_lock:
            if cls._app_initialized:
                return True
            if cls._init_attempted and not force:
                return False

            cls._init_attempted = True
            try:
                import firebase_admin
                from firebase_admin import credentials

                if firebase_admin._apps:
                    cls._app_initialized = True
                    return True

                raw_json = ""
                raw_path = ""
                if has_app_context():
                    raw_json = current_app.config.get("FIREBASE_CREDENTIALS_JSON", "") or ""
                    raw_path = current_app.config.get("FIREBASE_CREDENTIALS_PATH", "") or ""
                else:
                    raw_json = os.getenv("FIREBASE_CREDENTIALS_JSON", "")
                    raw_path = os.getenv("FIREBASE_CREDENTIALS_PATH", "")

                cert_dict = cls._parse_credentials_json(raw_json)
                if cert_dict is not None:
                    cred = credentials.Certificate(cert_dict)
                else:
                    resolved_path = cls._resolve_credentials_path(raw_path)
                    if not resolved_path or not os.path.isfile(resolved_path):
                        logger.info(
                            "FCM push dinonaktifkan: kredensial Firebase belum dikonfigurasi (%s).",
                            resolved_path or "empty",
                        )
                        return False
                    cred = credentials.Certificate(resolved_path)

                firebase_admin.initialize_app(cred)
                cls._app_initialized = True
                logger.info("Firebase Admin SDK berhasil diinisialisasi untuk FCM.")
                return True
            except Exception as exc:
                logger.warning("Gagal menginisialisasi Firebase Admin SDK: %s", exc)
                return False

    @staticmethod
    def _stringify_data(data: dict[str, Any] | None) -> dict[str, str]:
        if not data:
            return {"route": "/notification"}
        payload: dict[str, str] = {}
        for key, value in data.items():
            if value is not None:
                payload[str(key)] = str(value)
        payload.setdefault("route", "/notification")
        return payload

    @classmethod
    def send_to_token(
        cls,
        token: str,
        title: str,
        body: str,
        data: dict[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> tuple[bool, bool]:
        """Mengirim satu push notification ke token perangkat. Return: (sent_ok, is_unregistered)."""
        cleaned_token = (token or "").strip()
        if not cleaned_token:
            return False, False

        if not cls._ensure_initialized(force=force):
            return False, False

        try:
            from firebase_admin import messaging

            msg = messaging.Message(
                token=cleaned_token,
                notification=messaging.Notification(
                    title=(title or "")[:150],
                    body=(body or "")[:1000],
                ),
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(
                        channel_id=cls.CHANNEL_ID,
                    ),
                ),
                data=cls._stringify_data(data),
            )
            messaging.send(msg)
            return True, False
        except Exception as exc:
            from firebase_admin import messaging

            if isinstance(exc, messaging.UnregisteredError):
                logger.info("Token FCM sudah tidak terdaftar di Firebase; menandai untuk dibersihkan.")
                return False, True
            logger.warning("Gagal mengirim push notification FCM ke token perangkat: %s", exc)
            return False, False

    @classmethod
    def send_to_tokens(
        cls,
        tokens: list[str],
        title: str,
        body: str,
        data: dict[str, Any] | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Mengirim push notification multicast dalam batch maks. 500 token."""
        unique_tokens = list(
            dict.fromkeys(
                t.strip() for t in (tokens or []) if isinstance(t, str) and t.strip()
            )
        )
        summary: dict[str, Any] = {
            "sent": 0,
            "failed": 0,
            "unregistered_tokens": [],
        }
        if not unique_tokens:
            return summary

        if not cls._ensure_initialized(force=force):
            return summary

        try:
            from firebase_admin import messaging

            stringified_data = cls._stringify_data(data)
            android_cfg = messaging.AndroidConfig(
                priority="high",
                notification=messaging.AndroidNotification(
                    channel_id=cls.CHANNEL_ID,
                ),
            )
            notification_cfg = messaging.Notification(
                title=(title or "")[:150],
                body=(body or "")[:1000],
            )

            for idx in range(0, len(unique_tokens), cls.MAX_MULTICAST_TOKENS):
                chunk = unique_tokens[idx : idx + cls.MAX_MULTICAST_TOKENS]
                multicast_msg = messaging.MulticastMessage(
                    tokens=chunk,
                    notification=notification_cfg,
                    android=android_cfg,
                    data=stringified_data,
                )
                batch_response = messaging.send_each_for_multicast(multicast_msg)
                summary["sent"] += int(batch_response.success_count)
                summary["failed"] += int(batch_response.failure_count)

                for token_value, send_res in zip(chunk, batch_response.responses):
                    if not send_res.success and isinstance(
                        send_res.exception, messaging.UnregisteredError
                    ):
                        summary["unregistered_tokens"].append(token_value)
        except Exception as exc:
            logger.warning("Gagal mengirim multicast push notification FCM: %s", exc)

        return summary
