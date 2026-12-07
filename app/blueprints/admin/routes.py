import os
import re
import csv
import hmac
import math
import uuid
import time
import shutil
import secrets
import tempfile
from functools import wraps
from datetime import datetime, timezone
import pandas as pd
from werkzeug.utils import secure_filename
from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
    jsonify,
    current_app,
)
from app.extensions import db, bcrypt
from app.models import (
    Admin,
    MLModel,
    DatasetMetadata,
    PredictionLog,
    SystemAuditLog,
    MarketStatistic,
    MasterLocation,
)
from app.services.ml_service import MLService
from app.services.dataset_service import DatasetService
from app.services.training_service import TrainingService
from app.services.notification_service import NotificationService
from app.middlewares.rate_limit import rate_limit
import logging

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin", __name__, template_folder="../templates")


def _get_csrf_token() -> str:
    """Menghasilkan atau mengembalikan token CSRF berbasis sesi administrator."""
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["_csrf_token"] = token
    return token


@admin_bp.app_context_processor
def _inject_admin_csrf():
    return {"csrf_token": _get_csrf_token}


@admin_bp.before_request
def _verify_admin_csrf():
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    csrf_enabled = current_app.config.get(
        "WTF_CSRF_ENABLED", not current_app.config.get("TESTING", False)
    )
    if not csrf_enabled:
        return None
    session_token = session.get("_csrf_token") or ""
    req_token = request.form.get("csrf_token") or request.headers.get("X-CSRFToken") or ""
    if not session_token or not req_token or not hmac.compare_digest(session_token, req_token):
        if request.is_json:
            return jsonify({"status": "error", "message": "Token CSRF tidak valid."}), 403
        flash("Sesi formulir tidak valid atau kedaluwarsa. Silakan coba lagi.", "danger")
        return redirect(url_for("admin.login" if "admin_id" not in session else "admin.dashboard")), 403
    return None

def _sync_locations_for_model(model_obj):
    """Menyelaraskan MasterLocation dan MarketStatistic dengan dataset milik model aktif."""
    ds_path = TrainingService.resolve_model_dataset_path(model_obj)
    if ds_path and os.path.exists(ds_path):
        DatasetService.sync_locations_and_stats_from_csv(ds_path)


def _get_active_session_admin():
    """Mengambil objek Admin aktif dari basis data berdasarkan ID sesi saat ini."""
    admin_id = session.get("admin_id")
    if not admin_id:
        return None
    try:
        admin_uuid = uuid.UUID(str(admin_id))
    except (ValueError, TypeError):
        return None
    return Admin.query.filter_by(id=admin_uuid, is_active=True).first()


def admin_login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not _get_active_session_admin():
            session.clear()
            flash("Sesi administrator tidak valid atau akun non-aktif. Silakan login kembali.", "warning")
            return redirect(url_for("admin.login"))
        return f(*args, **kwargs)
    return decorated_function


@admin_bp.route("/login", methods=["GET", "POST"])
@rate_limit(
    limit=10,
    window_seconds=60,
    key_prefix="admin_login",
    methods=("POST",),
    html_template="admin/login.html",
)
def login():
    # Jika sudah login, langsung alihkan ke dashboard
    if "admin_id" in session:
        return redirect(url_for("admin.dashboard"))

    if request.method == "POST":
        identity = request.form.get("identity", "").strip().lower()
        password = request.form.get("password", "")

        if not identity or not password:
            flash("Email/username dan kata sandi wajib diisi.", "danger")
            return render_template("admin/login.html")

        # Cari berdasarkan email atau username
        admin = Admin.query.filter(
            (db.func.lower(Admin.email) == identity) | (db.func.lower(Admin.username) == identity)
        ).first()

        if not admin or not bcrypt.check_password_hash(admin.password_hash, password):
            flash("Email/username atau kata sandi salah.", "danger")
            return render_template("admin/login.html")

        if not admin.is_active:
            flash("Akun administrator non-aktif.", "danger")
            return render_template("admin/login.html")

        # Rotasi sesi & CSRF token setelah autentikasi berhasil
        session.clear()
        session.permanent = True
        session["_csrf_token"] = secrets.token_urlsafe(32)
        session["admin_id"] = str(admin.id)
        session["admin_name"] = admin.full_name
        session["admin_email"] = admin.email
        session["admin_username"] = admin.username

        # Catat jejak audit
        try:
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=admin.id,
                action_type="LOGIN_SUCCESS",
                module_name="ADMIN_AUTH",
                description=f"Administrator '{admin.username}' berhasil masuk ke dashboard",
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)
            db.session.commit()
        except Exception:
            db.session.rollback()

        flash(f"Selamat datang, {admin.full_name}.", "success")
        return redirect(url_for("admin.dashboard"))

    return render_template("admin/login.html")


@admin_bp.route("/logout", methods=["POST"])
def logout():
    admin_id = session.get("admin_id")
    if admin_id:
        try:
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=uuid.UUID(admin_id),
                action_type="LOGOUT",
                module_name="ADMIN_AUTH",
                description=f"Administrator '{session.get('admin_username')}' keluar dari sesi",
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)
            db.session.commit()
        except Exception:
            db.session.rollback()

    session.clear()
    flash("Anda telah keluar.", "info")
    return redirect(url_for("admin.login"))


def _get_datasets_used_by_models(exclude_model_id=None) -> set:
    """Mengumpulkan nama berkas dataset yang masih direferensikan oleh model selain model tertentu."""
    artefact_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "models_artefacts"))
    used = set()
    query = MLModel.query
    if exclude_model_id is not None:
        query = query.filter(MLModel.id != exclude_model_id)
    for model in query.all():
        slug = model.version.replace(".", "_")
        ev_path = os.path.join(artefact_dir, f"hasil_xgb_{slug}.pkl")
        if os.path.exists(ev_path):
            try:
                import joblib
                ev = joblib.load(ev_path)
                if ev.get("Dataset_File"):
                    used.add(ev["Dataset_File"])
            except Exception:
                pass
    return used


def _upsert_dataset_metadata(filename: str, total_records: int, file_size_bytes: int, admin_uuid):
    """Memperbarui atau menyisipkan metadata dataset secara unik berdasarkan file_name."""
    existing = (
        DatasetMetadata.query.filter_by(file_name=filename)
        .order_by(DatasetMetadata.created_at.desc())
        .all()
    )
    now = datetime.now(timezone.utc)
    if existing:
        primary = existing[0]
        primary.file_path = f"uploads/datasets/{filename}"
        primary.total_records = total_records
        primary.file_size_bytes = file_size_bytes
        primary.uploaded_by = admin_uuid
        primary.created_at = now
        for dup in existing[1:]:
            db.session.delete(dup)
        return primary

    new_dataset = DatasetMetadata(
        id=uuid.uuid4(),
        file_name=filename,
        file_path=f"uploads/datasets/{filename}",
        total_records=total_records,
        file_size_bytes=file_size_bytes,
        uploaded_by=admin_uuid,
        created_at=now,
    )
    db.session.add(new_dataset)
    return new_dataset


def _prune_missing_datasets(datasets: list) -> list:
    """Menyingkirkan metadata yatim yang berkas CSV-nya sudah tidak ada di disk."""
    upload_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "uploads", "datasets"))
    valid = []
    removed = False
    for ds in datasets:
        candidate_upload = os.path.join(upload_dir, ds.file_name)
        candidate_rel = os.path.normpath(os.path.join(current_app.root_path, "..", ds.file_path or ""))
        if os.path.exists(candidate_upload) or (ds.file_path and os.path.exists(candidate_rel)):
            valid.append(ds)
        else:
            db.session.delete(ds)
            removed = True
    if removed:
        db.session.commit()
    return valid


def _version_sort_key(model: MLModel) -> tuple:
    """Menghasilkan kunci urut numerik semantik dari string versi (mis. v1.10.0 > v1.2.0)."""
    nums = [int(part) for part in re.findall(r"\d+", model.version or "0")]
    return (tuple(nums), model.version or "")


@admin_bp.route("/", methods=["GET"])
@admin_bp.route("/dashboard", methods=["GET"])
@admin_login_required
def dashboard():
    admin_id = session.get("admin_id")
    admin_user = db.session.get(Admin, uuid.UUID(admin_id)) if admin_id else Admin.query.first()
    
    active_model = MLModel.query.filter_by(is_active=True).first()
    all_models = sorted(MLModel.query.all(), key=_version_sort_key)
    all_datasets = _prune_missing_datasets(
        DatasetMetadata.query.order_by(DatasetMetadata.created_at.desc()).all()
    )

    # Selaraskan dataset yang tampil dengan model yang sedang aktif
    dataset = None
    if active_model:
        resolved_ds_path = TrainingService.resolve_model_dataset_path(active_model)
        if resolved_ds_path:
            ds_name = os.path.basename(resolved_ds_path)
            dataset = DatasetMetadata.query.filter_by(file_name=ds_name).first()
            if not dataset and os.path.exists(resolved_ds_path):
                from types import SimpleNamespace
                from datetime import datetime, timezone
                try:
                    with open(resolved_ds_path, mode="r", encoding="utf-8", errors="ignore") as f:
                        row_count = max(sum(1 for _ in f) - 1, 0)
                except OSError:
                    row_count = 0
                dataset = SimpleNamespace(
                    file_name=ds_name,
                    file_path=f"uploads/datasets/{ds_name}",
                    total_records=row_count,
                    file_size_bytes=os.path.getsize(resolved_ds_path),
                    created_at=datetime.fromtimestamp(
                        os.path.getmtime(resolved_ds_path), tz=timezone.utc
                    ),
                )

    if not dataset:
        dataset = DatasetMetadata.query.order_by(DatasetMetadata.created_at.desc()).first()

    # Hitung jumlah data bersih setelah preprocessing (dari metadata evaluasi model aktif)
    raw_dataset_rows = int(dataset.total_records) if dataset and dataset.total_records else 0
    active_dataset_rows = raw_dataset_rows
    if active_model:
        ver_slug = active_model.version.replace(".", "_")
        artefact_dir = os.path.join(current_app.root_path, "..", "models_artefacts")
        eval_candidates = (
            [os.path.join(artefact_dir, "hasil_xgb.pkl")]
            if active_model.version in ["v1.0.0", "v1.0"]
            else [
                os.path.join(artefact_dir, f"hasil_xgb_{ver_slug}.pkl"),
                os.path.join(artefact_dir, "hasil_xgb.pkl"),
            ]
        )
        for ev_path in eval_candidates:
            if os.path.exists(ev_path):
                try:
                    import joblib
                    ev_data = joblib.load(ev_path)
                    clean_total = ev_data.get("Total_Dataset_Rows")
                    raw_total = ev_data.get("Raw_Dataset_Rows")
                    if clean_total:
                        active_dataset_rows = int(clean_total)
                    if raw_total:
                        raw_dataset_rows = int(raw_total)
                    if clean_total or raw_total:
                        break
                except Exception:
                    pass
    prediction_logs = PredictionLog.query.order_by(PredictionLog.created_at.desc()).limit(15).all()
    audit_logs = SystemAuditLog.query.order_by(SystemAuditLog.created_at.desc()).limit(10).all()
    market_stats = MarketStatistic.query.filter(MarketStatistic.district.is_(None)).all()
    all_locations = MasterLocation.query.order_by(MasterLocation.city, MasterLocation.district).all()

    total_predictions = PredictionLog.query.count()
    total_locations = MasterLocation.query.count()
    
    # Hitung rata-rata latensi
    avg_latency_query = db.session.query(db.func.avg(PredictionLog.latency_ms)).scalar()
    avg_latency = round(float(avg_latency_query), 1) if avg_latency_query else 0.0
    total_tables = len(db.metadata.tables)

    # Susun daftar unik kota/wilayah dari master locations
    cities = []
    seen_cities = set()
    for loc in all_locations:
        if loc.city and loc.city not in seen_cities:
            seen_cities.add(loc.city)
            cities.append(loc.city)

    # Distribusi kota kueri prediksi (hanya kota aktif di MasterLocation)
    city_query_stats = []
    if cities:
        city_query_rows = (
            db.session.query(PredictionLog.city, db.func.count(PredictionLog.id))
            .filter(PredictionLog.city.in_(cities))
            .group_by(PredictionLog.city)
            .order_by(db.func.count(PredictionLog.id).desc())
            .limit(6)
            .all()
        )
        city_query_stats = [{"city": row[0], "count": int(row[1])} for row in city_query_rows]

    # FR-WEB-03: Pratinjau struktur tabular 10 baris pertama
    preview_headers = ["price", "bed", "bath", "carport", "surface_area", "building_area", "district", "city"]
    preview_rows = []

    # Cek ketersediaan file dataset aktual di disk
    dataset_file_path = None
    if dataset:
        possible_paths = [
            dataset.file_path,
            os.path.join(current_app.root_path, "..", dataset.file_path),
            os.path.join(current_app.root_path, "..", "uploads", "datasets", dataset.file_name),
        ]
        for p in possible_paths:
            if os.path.exists(p):
                dataset_file_path = p
                break

    if dataset_file_path and os.path.exists(dataset_file_path):
        try:
            with open(dataset_file_path, mode="r", encoding="utf-8", errors="ignore") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if header:
                    preview_headers = [h.strip() for h in header]
                for idx, row in enumerate(reader):
                    if idx >= 10:
                        break
                    preview_rows.append(row)
        except Exception:
            pass

    if not preview_rows:
        preview_rows = []

    return render_template(
        "admin/dashboard.html",
        admin=admin_user,
        active_model=active_model,
        models=all_models,
        dataset=dataset,
        active_dataset_rows=active_dataset_rows,
        raw_dataset_rows=raw_dataset_rows,
        all_datasets=all_datasets,
        preview_headers=preview_headers,
        preview_rows=preview_rows,
        prediction_logs=prediction_logs,
        audit_logs=audit_logs,
        market_stats=market_stats,
        cities=cities,
        total_predictions=total_predictions,
        total_locations=total_locations,
        total_tables=total_tables,
        avg_latency=avg_latency,
        city_query_stats=city_query_stats,
        all_locations=all_locations,
    )


@admin_bp.route("/dataset/upload", methods=["POST"])
@admin_login_required
def upload_dataset():
    """
    FR-WEB-03: Unggah berkas CSV dataset baru, kalkulasi jumlah baris & ukuran,
    simpan ke basis data, dan catat jejak audit (FR-WEB-05).
    """
    if "dataset_file" not in request.files:
        flash("Belum ada berkas yang dipilih.", "danger")
        return redirect(url_for("admin.dashboard"))

    file = request.files["dataset_file"]
    if not file or file.filename == "":
        flash("Pilih berkas CSV terlebih dahulu.", "warning")
        return redirect(url_for("admin.dashboard"))

    if not file.filename.lower().endswith(".csv"):
        flash("Format berkas tidak valid. Harus .csv.", "danger")
        return redirect(url_for("admin.dashboard"))

    split_ratio = request.form.get("split_ratio", "80:20")
    if "combine_mode_submitted" in request.form:
        combine_existing = "combine_existing" in request.form
    elif "combine_existing" in request.form:
        combine_existing = request.form.get("combine_existing", "true").lower() in ("true", "1", "on", "yes")
    else:
        combine_existing = True
    filename = secure_filename(file.filename)
    if not filename:
        filename = f"dataset_{int(time.time())}.csv"

    upload_dir = os.path.join(current_app.root_path, "..", "uploads", "datasets")
    os.makedirs(upload_dir, exist_ok=True)
    file_path = os.path.join(upload_dir, filename)

    try:
        # Simpan sementara di staging agar file gagal/kurang dari 20 baris tidak masuk folder datasets
        with tempfile.TemporaryDirectory() as tmpdir:
            stage_path = os.path.join(tmpdir, filename)
            file.save(stage_path)
            file_size_bytes = os.path.getsize(stage_path)

            active_model = MLModel.query.filter_by(is_active=True).first()
            total_records, total_locations, total_market_records = DatasetService.validate_csv(stage_path)

            admin_id = session.get("admin_id")
            admin_uuid = uuid.UUID(admin_id) if admin_id else Admin.query.first().id

            # Latih model baru terlebih dahulu sebelum menyalin file atau menyimpan metadata DB
            base_ds_path = TrainingService.resolve_model_dataset_path(active_model) if combine_existing else None
            new_model, eval_data = TrainingService.train_model(
                dataset_path=stage_path,
                split_ratio=split_ratio,
                admin_id=admin_uuid,
                activate_immediately=False,
                base_dataset_path=base_ds_path,
                combine_with_base=combine_existing,
            )

            if not active_model:
                DatasetService.sync_locations_and_stats_from_csv(stage_path)

            used_filename = eval_data.get("Dataset_File")
            if used_filename == filename and filename not in ["jakarta_house_v3.csv", "jakarta_house_master.csv"]:
                shutil.copy2(stage_path, file_path)
                _upsert_dataset_metadata(filename, total_records, file_size_bytes, admin_uuid)

            # Catat jejak audit unggahan setelah validasi dan training sukses (FR-WEB-05)
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=admin_uuid,
                action_type="DATASET_UPLOAD",
                module_name="DATASET_MANAGEMENT",
                description=(
                    f"Mengunggah dataset properti baru '{filename}' "
                    f"({total_records:,} baris, {total_locations} wilayah, "
                    f"{total_market_records} statistik pasar, {file_size_bytes/1024:.1f} KB, Split {split_ratio})"
                ),
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)
            db.session.commit()

            NotificationService.safe_broadcast_notification(
                title="Pembaruan Dataset Properti",
                message=f"Dataset '{filename}' telah diunggah dan model {new_model.version} siap digunakan.",
                notif_type="MARKET_UPDATE",
            )

            r2_pct = round(eval_data["Testing"]["R2"] * 100, 2)
            counts = eval_data.get("counts", {})
            base_cnt = counts.get("base_count", 0)
            added_cnt = counts.get("added_count", total_records)

            if added_cnt > 0 and base_cnt > 0:
                flash(
                    f"Dataset '{filename}' berhasil diunggah dan digabungkan dengan dataset lama. Model {new_model.version} siap (R²={r2_pct}%).",
                    "success",
                )
            else:
                flash(
                    f"Dataset '{filename}' berhasil diunggah. Model {new_model.version} siap (R²={r2_pct}%).",
                    "success",
                )
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mengunggah atau memproses dataset")
        flash("Terjadi kesalahan internal saat mengunggah dataset. Silakan periksa log server.", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/quick-predict", methods=["POST"])
@admin_login_required
def quick_predict():
    """Simulasi inferensi langsung dari dashboard untuk demonstrasi fungsional."""
    start_time = time.time()
    city = request.form.get("city", "").strip()
    district = request.form.get("district", "").strip()

    if not city or not district or len(city) > 50 or len(district) > 50:
        flash("Kota dan kecamatan wajib diisi (maksimal 50 karakter).", "danger")
        return redirect(url_for("admin.dashboard"))

    try:
        surface_area = float(request.form.get("surface_area", ""))
        building_area = float(request.form.get("building_area", ""))
        bed = int(request.form.get("bed", ""))
        bath = int(request.form.get("bath", ""))
        carport = int(request.form.get("carport", ""))
    except (ValueError, TypeError):
        flash("Semua parameter spesifikasi properti wajib diisi dengan angka valid.", "danger")
        return redirect(url_for("admin.dashboard"))

    if (
        not math.isfinite(surface_area)
        or not math.isfinite(building_area)
        or surface_area < 1
        or surface_area > 999999.99
        or building_area < 1
        or building_area > 999999.99
        or bed < 0
        or bath < 0
        or carport < 0
    ):
        flash("Nilai luas minimal 1 m² dan jumlah kamar/carport minimal 0.", "danger")
        return redirect(url_for("admin.dashboard"))

    # Eksekusi inferensi menggunakan model ML riil (XGBoost Pipeline)
    calculated_price, tolerance, model_info, elapsed_ms = MLService.predict(
        city=city,
        district=district,
        surface_area=surface_area,
        building_area=building_area,
        bed=bed,
        bath=bath,
        carport=carport
    )
    model_ver = model_info.get("version", "v1.0.0")

    admin_id = session.get("admin_id")
    new_log = PredictionLog(
        id=uuid.uuid4(),
        user_id=None,
        city=city,
        district=district,
        surface_area=surface_area,
        building_area=building_area,
        bed=bed,
        bath=bath,
        carport=carport,
        predicted_price=round(calculated_price, 2),
        model_version=model_ver,
        latency_ms=elapsed_ms,
        client_ip=request.remote_addr or "127.0.0.1",
        created_at=datetime.now(timezone.utc),
    )

    try:
        db.session.add(new_log)
        db.session.commit()
        flash(
            f"Estimasi {district}, {city}: Rp {calculated_price:,.0f} ({elapsed_ms} ms, {model_ver}).",
            "success",
        )
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mencatat log quick predict")
        flash("Terjadi kesalahan internal saat mencatat log prediksi.", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/retrain", methods=["POST"])
@admin_login_required
def retrain():
    """Eksekusi pelatihan ulang model ML menggunakan dataset terbaru."""
    admin_id = session.get("admin_id")
    admin_uuid = uuid.UUID(admin_id) if admin_id else Admin.query.first().id
    payload = request.get_json(silent=True) if request.is_json else None
    if isinstance(payload, dict):
        split_ratio = str(payload.get("split_ratio", "80:20"))
        activate_raw = payload.get("activate", False)
        activate = activate_raw if isinstance(activate_raw, bool) else str(activate_raw).lower() in ["true", "1", "yes"]
    else:
        split_ratio = request.form.get("split_ratio", "80:20")
        activate = request.form.get("activate", "false").lower() in ["true", "1", "yes"]

    try:
        new_model, eval_data = TrainingService.train_model(
            split_ratio=split_ratio,
            admin_id=admin_uuid,
            activate_immediately=activate,
        )
        r2_pct = round(eval_data["Testing"]["R2"] * 100, 2)
        status_note = "aktif" if activate else "standby"
        msg = f"Model {new_model.version} berhasil dilatih (R²={r2_pct}%, status {status_note})."

        NotificationService.safe_broadcast_notification(
            title=f"Model Prediksi Baru ({new_model.version})",
            message=f"Model ML {new_model.version} telah dilatih dengan akurasi R² {r2_pct}%.",
            notif_type="SYSTEM",
        )

        if request.is_json:
            return jsonify({
                "status": "success",
                "message": msg,
                "data": {
                    "model_id": str(new_model.id),
                    "version": new_model.version,
                    "r2_score": float(new_model.r2_score),
                    "mae_score": float(new_model.mae_score),
                    "rmse_score": float(new_model.rmse_score),
                    "is_active": new_model.is_active,
                }
            }), 201

        flash(msg, "success")
    except Exception:
        logger.exception("Gagal mengeksekusi retraining model")
        if request.is_json:
            return jsonify({
                "status": "error",
                "message": "Gagal melatih model karena kesalahan internal server."
            }), 500
        flash("Gagal melatih model karena kesalahan internal server. Silakan periksa log server.", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/switch-model/<uuid:model_id>", methods=["POST"])
@admin_login_required
def switch_model(model_id):
    """Mengubah status model aktif produksi."""
    target_model = db.session.get(MLModel, model_id)
    if not target_model:
        flash("Model tidak ditemukan.", "danger")
        return redirect(url_for("admin.dashboard"))

    try:
        # Nonaktifkan model lain terlebih dahulu dengan flush agar tidak melanggar partial unique index idx_ml_models_active
        MLModel.query.update({MLModel.is_active: False})
        db.session.flush()
        target_model.is_active = True

        admin_id = session.get("admin_id")
        if admin_id:
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=uuid.UUID(admin_id),
                action_type="MODEL_SWITCH",
                module_name="ML_REGISTRY",
                description=f"Mengalihkan model inferensi aktif ke {target_model.model_name} ({target_model.version})",
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)

        _sync_locations_for_model(target_model)
        db.session.commit()

        # Invalidate in-memory cache agar MLService langsung memuat target_model.model_file_path
        MLService.reset_cache()

        NotificationService.safe_broadcast_notification(
            title=f"Model Aktif Diperbarui ({target_model.version})",
            message=f"Sistem prediksi kini menggunakan model {target_model.model_name} versi {target_model.version}.",
            notif_type="SYSTEM",
        )

        flash(f"Model aktif berhasil dialihkan ke {target_model.version}.", "success")
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mengalihkan model aktif")
        flash("Terjadi kesalahan internal saat mengalihkan model aktif.", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/delete-model/<uuid:model_id>", methods=["POST"])
@admin_login_required
def delete_model(model_id):
    """Menghapus model ML non-utama dan membersihkan artefak serta dataset terkait (Opsi B)."""
    target_model = db.session.get(MLModel, model_id)
    if not target_model:
        flash("Model tidak ditemukan.", "danger")
        return redirect(url_for("admin.dashboard"))

    if target_model.version in ["v1.0.0", "v1.0"]:
        flash("Model utama (v1.0.0) tidak dapat dihapus.", "warning")
        return redirect(url_for("admin.dashboard"))

    if target_model.is_active:
        flash("Model yang sedang aktif tidak dapat dihapus.", "warning")
        return redirect(url_for("admin.dashboard"))

    model_version = target_model.version
    model_name = target_model.model_name

    try:
        ver_slug = model_version.replace(".", "_")
        artefact_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "models_artefacts"))
        upload_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "uploads", "datasets"))

        # 1. Cari dataset yang terkait dengan model ini dari file evaluasi
        dataset_to_clean = None
        eval_file = os.path.join(artefact_dir, f"hasil_xgb_{ver_slug}.pkl")
        if os.path.exists(eval_file):
            try:
                import joblib
                ev = joblib.load(eval_file)
                dataset_to_clean = ev.get("Dataset_File")
            except Exception:
                pass

        # 2. Hapus berkas biner model .pkl dan hasil_xgb_{ver_slug}.pkl
        files_to_remove = [
            eval_file,
            os.path.join(artefact_dir, f"house_price_xgb_{ver_slug}.pkl"),
        ]
        if target_model.model_file_path:
            specific_path = os.path.normpath(os.path.join(current_app.root_path, "..", target_model.model_file_path))
            if specific_path not in files_to_remove:
                files_to_remove.append(specific_path)

        for fpath in files_to_remove:
            if os.path.exists(fpath) and os.path.basename(fpath) not in ["house_price_xgb_model.pkl", "hasil_xgb.pkl"]:
                try:
                    os.remove(fpath)
                except OSError as err:
                    logger.warning(f"Gagal menghapus berkas artefak {fpath}: {err}")

        # 3. Hapus berkas dataset gabungan versi ini & dataset tambahan terkait jika bukan berkas bawaan utama
        ver_master_name = f"jakarta_house_master_{ver_slug}.csv"
        candidates_to_clean = [ver_master_name]
        if dataset_to_clean:
            candidates_to_clean.append(dataset_to_clean)

        # Kumpulkan dataset yang masih dipakai model lain agar tidak terhapus
        used_by_others = _get_datasets_used_by_models(exclude_model_id=target_model.id)

        for ds_name in dict.fromkeys(candidates_to_clean):
            if ds_name in ["jakarta_house_v3.csv", "jakarta_house_master.csv"] or ds_name in used_by_others:
                continue
            ds_path = os.path.join(upload_dir, ds_name)
            if os.path.exists(ds_path):
                try:
                    os.remove(ds_path)
                except OSError as err:
                    logger.warning(f"Gagal menghapus berkas dataset {ds_path}: {err}")
            for meta in DatasetMetadata.query.filter_by(file_name=ds_name).all():
                db.session.delete(meta)

        # 4. Bersihkan legacy jakarta_house_master.csv jika tidak diperlukan
        master_csv_path = os.path.join(upload_dir, "jakarta_house_master.csv")
        if os.path.exists(master_csv_path):
            try:
                os.remove(master_csv_path)
            except OSError:
                pass

        # 5. Hapus record MLModel dari basis data & selaraskan lokasi ke model aktif
        db.session.delete(target_model)
        db.session.flush()
        active_after_delete = MLModel.query.filter_by(is_active=True).first()
        _sync_locations_for_model(active_after_delete)

        # 6. Catat Jejak Audit (SystemAuditLog)
        admin_id = session.get("admin_id")
        if admin_id:
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=uuid.UUID(admin_id),
                action_type="MODEL_DELETE",
                module_name="ML_REGISTRY",
                description=f"Menghapus model {model_name} ({model_version}) beserta artefak biner dan dataset terkait (Opsi B)",
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)

        db.session.commit()
        MLService.reset_cache()

        flash(f"Model {model_version} berhasil dihapus.", "success")
    except Exception:
        db.session.rollback()
        logger.exception(f"Gagal menghapus model {model_version}")
        flash("Terjadi kesalahan internal saat menghapus model.", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/notifications/broadcast", methods=["POST"])
@admin_login_required
def broadcast_notification():
    """Mengirim notifikasi in-app broadcast ke seluruh pengguna mobile yang aktif."""
    payload = request.get_json(silent=True) if request.is_json else None
    if isinstance(payload, dict):
        title = (payload.get("title") or "").strip() if isinstance(payload.get("title"), str) else ""
        message = (payload.get("message") or "").strip() if isinstance(payload.get("message"), str) else ""
        raw_type = payload.get("notif_type") or payload.get("type") or "MARKET_UPDATE"
    else:
        title = (request.form.get("title") or "").strip()
        message = (request.form.get("message") or "").strip()
        raw_type = request.form.get("notif_type") or "MARKET_UPDATE"

    notif_type = raw_type.strip().upper() if isinstance(raw_type, str) else ""

    errors = []
    if len(title) < 3 or len(title) > 150:
        errors.append("Judul notifikasi harus antara 3 hingga 150 karakter")
    if len(message) < 5 or len(message) > 1000:
        errors.append("Isi pesan notifikasi harus antara 5 hingga 1000 karakter")
    if notif_type not in NotificationService.ALLOWED_TYPES:
        errors.append(f"Tipe notifikasi harus salah satu dari: {', '.join(sorted(NotificationService.ALLOWED_TYPES))}")

    if errors:
        error_msg = "; ".join(errors)
        if request.is_json:
            return jsonify({
                "status": "error",
                "error_code": "INVALID_INPUT_SCHEMA",
                "message": error_msg,
                "details": errors,
            }), 400
        flash(error_msg, "danger")
        return redirect(url_for("admin.dashboard"))

    try:
        recipients_count = NotificationService.broadcast_notification(
            title=title,
            message=message,
            notif_type=notif_type,
            commit=False,
        )

        admin_id = session.get("admin_id")
        admin_uuid = uuid.UUID(admin_id) if admin_id else None
        if not admin_uuid:
            fallback_admin = Admin.query.first()
            admin_uuid = fallback_admin.id if fallback_admin else None

        if admin_uuid:
            audit = SystemAuditLog(
                id=uuid.uuid4(),
                admin_id=admin_uuid,
                action_type="NOTIFICATION_BROADCAST",
                module_name="NOTIFICATIONS",
                description=(
                    f"Mengirim broadcast notifikasi [{notif_type}] "
                    f"'{title}' ke {recipients_count} pengguna aktif"
                ),
                ip_address=request.remote_addr or "127.0.0.1",
                user_agent=request.user_agent.string if request.user_agent else "Browser",
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(audit)

        db.session.commit()
        NotificationService.dispatch_push_broadcast(
            title=title,
            message=message,
            notif_type=notif_type,
        )
        success_msg = (
            f"Notifikasi '{title}' berhasil dikirim ke {recipients_count} pengguna aktif."
        )

        if request.is_json:
            return jsonify({
                "status": "success",
                "message": success_msg,
                "data": {
                    "recipients_count": recipients_count,
                    "type": notif_type,
                },
            }), 201

        flash(success_msg, "success")
    except Exception:
        db.session.rollback()
        logger.exception("Gagal mengirim broadcast notifikasi")
        if request.is_json:
            return jsonify({
                "status": "error",
                "error_code": "DATABASE_ERROR",
                "message": "Terjadi kesalahan internal saat mengirim broadcast notifikasi.",
            }), 500
        flash("Terjadi kesalahan internal saat mengirim broadcast notifikasi.", "danger")

    return redirect(url_for("admin.dashboard"))
