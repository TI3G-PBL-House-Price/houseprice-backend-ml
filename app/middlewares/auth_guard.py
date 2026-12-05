import jwt
import logging
from functools import wraps
from flask import request, jsonify, current_app
from app.models.user import User

logger = logging.getLogger(__name__)

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth_header = request.headers.get("Authorization")
        if not auth_header:
            return jsonify({
                "status": "error",
                "message": "Header Authorization diperlukan untuk mengakses endpoint ini"
            }), 401

        parts = auth_header.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return jsonify({
                "status": "error",
                "message": "Format header otentikasi tidak valid. Gunakan format 'Bearer <token>'"
            }), 401

        token = parts[1]
        try:
            payload = jwt.decode(
                token,
                current_app.config["JWT_SECRET_KEY"],
                algorithms=["HS256"]
            )
            user_id = payload.get("user_id")
            current_user = User.query.filter_by(id=user_id, is_active=True).first()

            if not current_user:
                return jsonify({
                    "status": "error",
                    "message": "Pengguna tidak ditemukan atau akun telah dinonaktifkan"
                }), 401

            token_version = payload.get("token_version")
            expected_version = int(current_user.token_version or 1)
            if (
                token_version is None
                or isinstance(token_version, bool)
                or not isinstance(token_version, int)
                or token_version != expected_version
            ):
                return jsonify({
                    "status": "error",
                    "error_code": "TOKEN_REVOKED",
                    "message": "Sesi token telah dicabut, silakan masuk kembali"
                }), 401

        except jwt.ExpiredSignatureError:
            return jsonify({
                "status": "error",
                "message": "Sesi token telah kedaluwarsa, silakan masuk kembali"
            }), 401
        except jwt.InvalidTokenError:
            return jsonify({
                "status": "error",
                "message": "Tanda tangan token tidak valid atau telah dimanipulasi"
            }), 401
        except Exception:
            logger.exception("Kesalahan internal saat memverifikasi token JWT")
            return jsonify({
                "status": "error",
                "message": "Terjadi kesalahan internal saat memverifikasi otentikasi"
            }), 401

        return f(current_user, *args, **kwargs)

    return decorated