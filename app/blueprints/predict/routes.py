import math
import uuid
import logging
from datetime import datetime, timezone
from flask import Blueprint, request, jsonify
from app.extensions import db
from app.models.log import PredictionLog
from app.middlewares.auth_guard import token_required
from app.middlewares.rate_limit import rate_limit
from app.services.ml_service import MLService
from app.services.notification_service import NotificationService

logger = logging.getLogger(__name__)
predict_bp = Blueprint("predict", __name__)


def _is_valid_area(value) -> bool:
    """Memvalidasi luas tanah/bangunan sebagai angka terhingga antara 1 dan 999,999.99 m²."""
    return (
        value is not None
        and not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and 1 <= value <= 999999.99
    )


@predict_bp.route("", methods=["POST"], strict_slashes=False)
@predict_bp.route("/", methods=["POST"], strict_slashes=False)
@rate_limit(limit=60, window_seconds=60, key_prefix="predict", methods=("POST",))
@token_required
def predict_price(current_user):
    """
    POST /api/v1/predict
    Strict Gate Protected: Menghitung estimasi harga properti berbasis model ML
    dan mencatat riwayat transaksi komputasi ke tabel prediction_logs.
    """
    payload = request.get_json(silent=True)
    if not payload or not isinstance(payload, dict):
        return jsonify({
            "status": "error",
            "error_code": "INVALID_INPUT_SCHEMA",
            "message": "Body permintaan JSON wajib disertakan",
            "details": ["Payload JSON tidak ditemukan atau format tidak valid"]
        }), 400

    details = []

    # Validasi city & district
    city = payload.get("city")
    if not city or not isinstance(city, str) or not city.strip():
        details.append("Field 'city' wajib diisi dengan nama kota/wilayah yang valid")
    else:
        city = city.strip()
        if len(city) > 50:
            details.append("Panjang 'city' maksimal 50 karakter")

    district = payload.get("district")
    if not district or not isinstance(district, str) or not district.strip():
        details.append("Field 'district' wajib diisi dengan nama kecamatan/kawasan yang valid")
    else:
        district = district.strip()
        if len(district) > 50:
            details.append("Panjang 'district' maksimal 50 karakter")

    # Validasi surface_area & building_area
    surface_area = payload.get("surface_area")
    if not _is_valid_area(surface_area):
        details.append("Nilai luas tanah (surface_area) harus berupa angka terhingga antara 1 dan 999999.99 m²")

    building_area = payload.get("building_area")
    if not _is_valid_area(building_area):
        details.append("Nilai luas bangunan (building_area) harus berupa angka terhingga antara 1 dan 999999.99 m²")

    # Validasi bed
    bed = payload.get("bed")
    if bed is None or not isinstance(bed, int) or isinstance(bed, bool) or bed < 0:
        details.append("Jumlah kamar tidur (bed) harus berupa bilangan bulat non-negatif (>= 0)")

    # Validasi bath
    bath = payload.get("bath")
    if bath is None or not isinstance(bath, int) or isinstance(bath, bool) or bath < 0:
        details.append("Jumlah kamar mandi (bath) harus berupa bilangan bulat non-negatif (>= 0)")

    # Validasi carport
    carport = payload.get("carport")
    if carport is None or not isinstance(carport, int) or isinstance(carport, bool) or carport < 0:
        details.append("Kapasitas carport harus berupa bilangan bulat non-negatif (>= 0)")

    if details:
        return jsonify({
            "status": "error",
            "error_code": "INVALID_INPUT_SCHEMA",
            "message": "Masukan data tidak valid atau batas nilai terlanggar",
            "details": details
        }), 400

    try:
        # Eksekusi inferensi melalui MLService
        predicted_price, tolerance_range, model_info, latency_ms = MLService.predict(
            city=city,
            district=district,
            surface_area=float(surface_area),
            building_area=float(building_area),
            bed=int(bed),
            bath=int(bath),
            carport=int(carport)
        )

        # Simpan jejak komputasi ke tabel prediction_logs yang terikat ke akun pengguna
        log_entry = PredictionLog(
            id=uuid.uuid4(),
            user_id=current_user.id,
            city=city,
            district=district,
            surface_area=surface_area,
            building_area=building_area,
            bed=bed,
            bath=bath,
            carport=carport,
            predicted_price=predicted_price,
            model_version=model_info.get("version", "v1.0.0"),
            latency_ms=latency_ms,
            client_ip=request.remote_addr or "127.0.0.1",
            created_at=datetime.now(timezone.utc)
        )
        db.session.add(log_entry)
        db.session.commit()

        try:
            if PredictionLog.query.filter_by(user_id=current_user.id).count() == 1:
                NotificationService.safe_create_notification(
                    user_id=current_user.id,
                    title="Prediksi Pertama Anda Berhasil!",
                    message=f"Estimasi properti di {district}, {city} telah tersimpan ke riwayat akun Anda.",
                    notif_type="SYSTEM",
                )
        except Exception as notif_exc:
            logger.warning(f"Gagal memeriksa trigger notifikasi prediksi pertama: {notif_exc}")

        return jsonify({
            "status": "success",
            "message": "Estimasi harga properti berhasil dihitung",
            "data": {
                "prediction_id": str(log_entry.id),
                "predicted_price": float(predicted_price),
                "currency": "IDR",
                "tolerance_range": {
                    "lower_bound": float(tolerance_range["lower_bound"]),
                    "upper_bound": float(tolerance_range["upper_bound"])
                },
                "model_info": {
                    "version": model_info.get("version", "v1.0.0"),
                    "algorithm": model_info.get("algorithm", "XGBRegressor (Utama)")
                },
                "performance": {
                    "latency_ms": latency_ms
                }
            }
        }), 200

    except Exception:
        db.session.rollback()
        logger.exception("Gagal mengeksekusi inferensi harga properti")
        return jsonify({
            "status": "error",
            "error_code": "INTERNAL_SERVER_ERROR",
            "message": "Terjadi kesalahan internal komputasi saat mengeksekusi inferensi",
            "details": ["Terjadi kesalahan internal pada layanan prediksi"]
        }), 500


@predict_bp.route("/history", methods=["GET"], strict_slashes=False)
@token_required
def get_prediction_history(current_user):
    """
    GET /api/v1/predict/history
    Strict Gate Protected: Menampilkan daftar riwayat kalkulasi prediksi milik pengguna aktif.
    Mendukung paginasi melalui query parameters 'limit' dan 'offset'.
    """
    try:
        limit = request.args.get("limit", default=20, type=int)
        offset = request.args.get("offset", default=0, type=int)
    except Exception:
        limit = 20
        offset = 0

    if limit is None or limit < 1:
        limit = 20
    elif limit > 100:
        limit = 100

    if offset is None or offset < 0:
        offset = 0

    try:
        records = (
            PredictionLog.query.filter_by(user_id=current_user.id)
            .order_by(PredictionLog.created_at.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )

        history_items = [
            {
                "id": str(item.id),
                "city": item.city,
                "district": item.district,
                "bed": int(item.bed),
                "bath": int(item.bath),
                "carport": int(item.carport),
                "surface_area": float(item.surface_area),
                "building_area": float(item.building_area),
                "predicted_price": float(item.predicted_price),
                "model_version": item.model_version,
                "created_at": item.created_at.isoformat() if item.created_at else None
            }
            for item in records
        ]

        return jsonify({
            "status": "success",
            "message": "Riwayat prediksi berhasil diambil",
            "data": history_items
        }), 200

    except Exception:
        logger.exception("Gagal mengambil riwayat prediksi pengguna")
        return jsonify({
            "status": "error",
            "error_code": "DATABASE_ERROR",
            "message": "Gagal mengambil data riwayat prediksi dari basis data",
            "details": ["Terjadi kesalahan internal pada basis data"]
        }), 500
