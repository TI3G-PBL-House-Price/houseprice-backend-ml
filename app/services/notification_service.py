import logging
import uuid
from datetime import datetime, timezone
from app.extensions import db
from app.models.notification import Notification
from app.models.user import User
from app.services.fcm_service import FcmPushService

logger = logging.getLogger(__name__)


class NotificationService:
    """Layanan terpusat untuk pembuatan dan pengiriman notifikasi in-app serta FCM push."""

    ALLOWED_TYPES = {"SYSTEM", "MARKET_UPDATE", "MARKET_TREND"}

    @staticmethod
    def normalize_type(notif_type: str) -> str:
        """Memastikan tipe notifikasi valid dan selalu dalam huruf kapital."""
        if not notif_type or not isinstance(notif_type, str):
            return "SYSTEM"
        cleaned = notif_type.strip().upper()
        return cleaned if cleaned in NotificationService.ALLOWED_TYPES else "SYSTEM"

    @staticmethod
    def _clear_unregistered_tokens(tokens: list[str]) -> None:
        cleaned = [t.strip() for t in (tokens or []) if isinstance(t, str) and t.strip()]
        if not cleaned:
            return
        try:
            User.query.filter(User.fcm_token.in_(cleaned)).update(
                {User.fcm_token: None},
                synchronize_session=False,
            )
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.warning("Gagal membersihkan token FCM usang: %s", exc)

    @staticmethod
    def dispatch_push_to_user(
        user_id,
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        notification_id: str | None = None,
    ) -> bool:
        """Mengirim push notification FCM ke satu user aktif jika memiliki fcm_token."""
        try:
            row = (
                User.query.filter_by(id=user_id, is_active=True)
                .with_entities(User.fcm_token)
                .first()
            )
            token = (row.fcm_token or "").strip() if row and row.fcm_token else ""
            if not token:
                return False

            resolved_type = NotificationService.normalize_type(notif_type)
            data = {
                "type": resolved_type,
                "route": "/notification",
            }
            if notification_id:
                data["notification_id"] = str(notification_id)

            sent_ok, is_unregistered = FcmPushService.send_to_token(
                token=token,
                title=title,
                body=message,
                data=data,
            )
            if is_unregistered:
                NotificationService._clear_unregistered_tokens([token])
            return sent_ok
        except Exception as exc:
            logger.warning("Gagal dispatch FCM push ke user %s: %s", user_id, exc)
            return False

    @staticmethod
    def dispatch_push_broadcast(
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
    ) -> int:
        """Mengirim multicast push notification FCM ke seluruh user aktif dengan fcm_token."""
        try:
            rows = (
                User.query.filter(
                    User.is_active.is_(True),
                    User.fcm_token.isnot(None),
                    User.fcm_token != "",
                )
                .with_entities(User.fcm_token)
                .distinct()
                .all()
            )
            tokens = [r.fcm_token.strip() for r in rows if r.fcm_token and r.fcm_token.strip()]
            if not tokens:
                return 0

            resolved_type = NotificationService.normalize_type(notif_type)
            result = FcmPushService.send_to_tokens(
                tokens=tokens,
                title=title,
                body=message,
                data={
                    "type": resolved_type,
                    "route": "/notification",
                },
            )
            unregistered = result.get("unregistered_tokens") or []
            if unregistered:
                NotificationService._clear_unregistered_tokens(unregistered)
            return int(result.get("sent", 0))
        except Exception as exc:
            logger.warning("Gagal dispatch broadcast FCM push: %s", exc)
            return 0

    @staticmethod
    def create_notification(
        user_id,
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        commit: bool = False,
        send_push: bool = True,
    ) -> Notification:
        """Membuat satu entri notifikasi in-app untuk pengguna tertentu."""
        resolved_type = NotificationService.normalize_type(notif_type)
        notif = Notification(
            id=uuid.uuid4(),
            user_id=user_id,
            title=(title or "").strip()[:150],
            message=(message or "").strip(),
            type=resolved_type,
            is_read=False,
            created_at=datetime.now(timezone.utc),
        )
        db.session.add(notif)
        if commit:
            db.session.commit()
            if send_push:
                NotificationService.dispatch_push_to_user(
                    user_id=user_id,
                    title=notif.title,
                    message=notif.message,
                    notif_type=resolved_type,
                    notification_id=str(notif.id),
                )
        return notif

    @staticmethod
    def broadcast_notification(
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        commit: bool = False,
        send_push: bool = True,
    ) -> int:
        """Mengirim notifikasi in-app ke seluruh pengguna mobile yang berstatus aktif."""
        resolved_type = NotificationService.normalize_type(notif_type)
        active_users = User.query.filter_by(is_active=True).with_entities(User.id).all()
        if not active_users:
            return 0

        now = datetime.now(timezone.utc)
        cleaned_title = (title or "").strip()[:150]
        cleaned_message = (message or "").strip()

        notifications = [
            Notification(
                id=uuid.uuid4(),
                user_id=row.id,
                title=cleaned_title,
                message=cleaned_message,
                type=resolved_type,
                is_read=False,
                created_at=now,
            )
            for row in active_users
        ]
        db.session.add_all(notifications)
        if commit:
            db.session.commit()
            if send_push:
                NotificationService.dispatch_push_broadcast(
                    title=cleaned_title,
                    message=cleaned_message,
                    notif_type=resolved_type,
                )
        return len(notifications)

    @staticmethod
    def safe_create_notification(
        user_id,
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        send_push: bool = True,
    ) -> bool:
        """Membuat dan meng-commit notifikasi secara aman tanpa menggagalkan alur utama."""
        try:
            NotificationService.create_notification(
                user_id=user_id,
                title=title,
                message=message,
                notif_type=notif_type,
                commit=True,
                send_push=send_push,
            )
            return True
        except Exception as exc:
            db.session.rollback()
            logger.warning(f"Gagal membuat notifikasi in-app untuk user {user_id}: {exc}")
            return False

    @staticmethod
    def safe_broadcast_notification(
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        send_push: bool = True,
    ) -> int:
        """Mengirim dan meng-commit broadcast notifikasi secara aman tanpa menggagalkan alur utama."""
        try:
            return NotificationService.broadcast_notification(
                title=title,
                message=message,
                notif_type=notif_type,
                commit=True,
                send_push=send_push,
            )
        except Exception as exc:
            db.session.rollback()
            logger.warning(f"Gagal mengirim broadcast notifikasi in-app: {exc}")
            return 0
