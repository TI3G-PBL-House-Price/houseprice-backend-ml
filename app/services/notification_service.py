import logging
import uuid
from datetime import datetime, timezone
from app.extensions import db
from app.models.notification import Notification
from app.models.user import User

logger = logging.getLogger(__name__)


class NotificationService:
    """Layanan terpusat untuk pembuatan dan pengiriman broadcast notifikasi in-app."""

    ALLOWED_TYPES = {"SYSTEM", "MARKET_UPDATE", "MARKET_TREND"}

    @staticmethod
    def normalize_type(notif_type: str) -> str:
        """Memastikan tipe notifikasi valid dan selalu dalam huruf kapital."""
        if not notif_type or not isinstance(notif_type, str):
            return "SYSTEM"
        cleaned = notif_type.strip().upper()
        return cleaned if cleaned in NotificationService.ALLOWED_TYPES else "SYSTEM"

    @staticmethod
    def create_notification(
        user_id,
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        commit: bool = False,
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
        return notif

    @staticmethod
    def broadcast_notification(
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
        commit: bool = False,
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
        return len(notifications)

    @staticmethod
    def safe_create_notification(
        user_id,
        title: str,
        message: str,
        notif_type: str = "SYSTEM",
    ) -> bool:
        """Membuat dan meng-commit notifikasi secara aman tanpa menggagalkan alur utama."""
        try:
            NotificationService.create_notification(
                user_id=user_id,
                title=title,
                message=message,
                notif_type=notif_type,
                commit=True,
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
    ) -> int:
        """Mengirim dan meng-commit broadcast notifikasi secara aman tanpa menggagalkan alur utama."""
        try:
            return NotificationService.broadcast_notification(
                title=title,
                message=message,
                notif_type=notif_type,
                commit=True,
            )
        except Exception as exc:
            db.session.rollback()
            logger.warning(f"Gagal mengirim broadcast notifikasi in-app: {exc}")
            return 0
