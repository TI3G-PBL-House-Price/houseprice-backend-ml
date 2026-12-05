import uuid
import logging
from flask import Blueprint, jsonify, request
from app.extensions import db
from app.models.notification import Notification
from app.middlewares.auth_guard import token_required

logger = logging.getLogger(__name__)
notifications_bp = Blueprint("notifications", __name__)


@notifications_bp.route("", methods=["GET"], strict_slashes=False)
@notifications_bp.route("/", methods=["GET"], strict_slashes=False)
@token_required
def get_user_notifications(current_user):
    """
    GET /api/v1/notifications
    Strict Gate Protected: Mengambil daftar notifikasi milik pengguna aktif
    beserta jumlah notifikasi yang belum dibaca (unread_count).
    Mendukung query opsional ?unread_only=true untuk menyaring pesan belum dibaca.
    """
    try:
        unread_only = request.args.get("unread_only", "").strip().lower() in ("true", "1", "yes")
        unread_count = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()

        query = Notification.query.filter_by(user_id=current_user.id)
        if unread_only:
            query = query.filter_by(is_read=False)

        notifications = query.order_by(Notification.created_at.desc()).all()

        items = [
            {
                "id": str(n.id),
                "title": n.title,
                "message": n.message,
                "type": n.type,
                "is_read": n.is_read,
                "created_at": n.created_at.isoformat() if n.created_at else None
            }
            for n in notifications
        ]

        return jsonify({
            "status": "success",
            "message": "Daftar notifikasi berhasil dimuat",
            "data": {
                "unread_count": unread_count,
                "items": items
            }
        }), 200

    except Exception:
        logger.exception("Gagal memuat daftar notifikasi pengguna")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal memuat notifikasi pengguna",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500


@notifications_bp.route("/<uuid:id>/read", methods=["PATCH"], strict_slashes=False)
@token_required
def mark_notification_as_read(current_user, id):
    """
    PATCH /api/v1/notifications/<uuid:id>/read
    Strict Gate Protected: Menandai sebuah notifikasi telah dibaca (is_read = TRUE).
    Hanya dapat dilakukan jika notifikasi tersebut milik pengguna aktif.
    """
    try:
        notif = Notification.query.filter_by(id=id, user_id=current_user.id).first()

        if not notif:
            return jsonify({
                "status": "error",
                "error_code": "RESOURCE_NOT_FOUND",
                "message": "Notifikasi tidak ditemukan atau bukan milik pengguna aktif",
                "details": [f"Notifikasi dengan ID '{id}' tidak ditemukan pada akun Anda"]
            }), 404

        notif.is_read = True
        db.session.commit()

        return jsonify({
            "status": "success",
            "message": "Status notifikasi berhasil diperbarui"
        }), 200

    except Exception:
        db.session.rollback()
        logger.exception("Gagal menandai notifikasi telah dibaca")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal memperbarui status notifikasi",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500


@notifications_bp.route("/read-all", methods=["PATCH"], strict_slashes=False)
@token_required
def mark_all_notifications_as_read(current_user):
    """
    PATCH /api/v1/notifications/read-all
    Strict Gate Protected: Menandai seluruh notifikasi belum dibaca milik pengguna aktif telah dibaca.
    """
    try:
        updated_count = (
            Notification.query.filter_by(user_id=current_user.id, is_read=False)
            .update({"is_read": True}, synchronize_session=False)
        )
        db.session.commit()

        return jsonify({
            "status": "success",
            "message": "Semua notifikasi berhasil ditandai telah dibaca",
            "data": {
                "updated_count": int(updated_count or 0)
            }
        }), 200

    except Exception:
        db.session.rollback()
        logger.exception("Gagal menandai seluruh notifikasi sebagai dibaca")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal menandai seluruh notifikasi sebagai dibaca",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500
