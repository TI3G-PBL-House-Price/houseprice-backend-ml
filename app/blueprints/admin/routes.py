import os
import csv
import uuid
import time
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
import logging

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin", __name__, template_folder="../templates")

def _sync_locations_for_model(model_obj):
    """Menyelaraskan MasterLocation dan MarketStatistic dengan dataset milik model aktif."""
    ds_path = TrainingService.resolve_model_dataset_path(model_obj)
    if ds_path and os.path.exists(ds_path):
        DatasetService.sync_locations_and_stats_from_csv(ds_path)


def admin_login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if "admin_id" not in session:
            flash("Silakan masuk terlebih dahulu untuk mengakses Web Admin Dashboard.", "warning")
            return redirect(url_for("admin.login"))
        return f(*args, **kwargs)
    return decorated_function


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    # Jika sudah login, langsung alihkan ke dashboard
    if "admin_id" in session:
        return redirect(url_for("admin.dashboard"))

    if request.method == "POST":
        identity = request.form.get("identity", "").strip().lower()
        password = request.form.get("password", "")

        if not identity or not password:
            flash("Identitas (Email/Username) dan kata sandi wajib diisi.", "danger")
            return render_template("admin/login.html")

        # Cari berdasarkan email atau username
        admin = Admin.query.filter(
            (db.func.lower(Admin.email) == identity) | (db.func.lower(Admin.username) == identity)
        ).first()

        if not admin or not bcrypt.check_password_hash(admin.password_hash, password):
            flash("Kredensial tidak valid. Periksa kembali email/username dan kata sandi Anda.", "danger")
            return render_template("admin/login.html")

        if not admin.is_active:
            flash("Akun administrator ini berstatus non-aktif. Hubungi tim teknis.", "danger")
            return render_template("admin/login.html")

        # Buat sesi aman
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

        flash(f"Selamat datang kembali, {admin.full_name}.", "success")
        return redirect(url_for("admin.dashboard"))

    return render_template("admin/login.html")


@admin_bp.route("/logout", methods=["GET", "POST"])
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
    flash("Anda telah berhasil keluar dari sesi administratif.", "info")
    return redirect(url_for("admin.login"))


@admin_bp.route("/", methods=["GET"])
@admin_bp.route("/dashboard", methods=["GET"])
@admin_login_required
def dashboard():
    admin_id = session.get("admin_id")
    admin_user = db.session.get(Admin, uuid.UUID(admin_id)) if admin_id else Admin.query.first()
    
    active_model = MLModel.query.filter_by(is_active=True).first()
    all_models = MLModel.query.order_by(MLModel.is_active.desc(), MLModel.r2_score.desc()).all()
    all_datasets = DatasetMetadata.query.order_by(DatasetMetadata.created_at.desc()).all()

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
        flash("Tidak ada berkas yang dipilih untuk diunggah.", "danger")
        return redirect(url_for("admin.dashboard"))

    file = request.files["dataset_file"]
    if not file or file.filename == "":
        flash("Silakan pilih berkas CSV dataset terlebih dahulu.", "warning")
        return redirect(url_for("admin.dashboard"))

    if not file.filename.lower().endswith(".csv"):
        flash("Format berkas tidak valid. Hanya berkas berekstensi .csv yang diizinkan.", "danger")
        return redirect(url_for("admin.dashboard"))

    split_ratio = request.form.get("split_ratio", "80:20")
    filename = secure_filename(file.filename)
    if not filename:
        filename = f"dataset_{int(time.time())}.csv"

    upload_dir = os.path.join(current_app.root_path, "..", "uploads", "datasets")
    os.makedirs(upload_dir, exist_ok=True)
    file_path = os.path.join(upload_dir, filename)

    try:
        file.save(file_path)
        file_size_bytes = os.path.getsize(file_path)

        active_model = MLModel.query.filter_by(is_active=True).first()
        if active_model:
            total_records, total_locations, total_market_records = (
                DatasetService.validate_csv(file_path)
            )
        else:
            total_records, total_locations, total_market_records = (
                DatasetService.sync_locations_and_stats_from_csv(file_path)
            )

        admin_id = session.get("admin_id")
        admin_uuid = uuid.UUID(admin_id) if admin_id else Admin.query.first().id

        new_dataset = DatasetMetadata(
            id=uuid.uuid4(),
            file_name=filename,
            file_path=f"uploads/datasets/{filename}",
            total_records=total_records,
            file_size_bytes=file_size_bytes,
            uploaded_by=admin_uuid,
            created_at=datetime.now(timezone.utc),
        )
        db.session.add(new_dataset)

        # Catat jejak audit (FR-WEB-05)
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

        # Otomatis gabungkan data baru dengan dataset model yang sedang aktif & latih model baru
        try:
            base_ds_path = TrainingService.resolve_model_dataset_path(active_model)
            new_model, eval_data = TrainingService.train_model(
                dataset_path=file_path,
                split_ratio=split_ratio,
                admin_id=admin_uuid,
                activate_immediately=False,
                base_dataset_path=base_ds_path,
            )
            r2_pct = round(eval_data["Testing"]["R2"] * 100, 2)
            mae_val = eval_data["Testing"].get("Mean absolute error", 0)
            mae_formatted = f"Rp {mae_val:,.0f}".replace(",", ".")
            counts = eval_data.get("counts", {})
            base_cnt = counts.get("base_count", 0)
            added_cnt = counts.get("added_count", total_records)
            tot_cnt = counts.get("total_count", eval_data.get("Total_Dataset_Rows", total_records))

            if added_cnt > 0 and base_cnt > 0:
                flash(
                    f"Dataset '{filename}' ({total_records:,} baris) berhasil diunggah dan digabungkan dengan dataset lama ({base_cnt:,} baris). "
                    f"Model baru {new_model.version} berhasil dilatih dari total {tot_cnt:,} data (R²={r2_pct}%, MAE={mae_formatted}). "
                    f"Silakan tinjau di tab 'Model Registry' untuk mengaktifkannya.",
                    "success",
                )
            else:
                flash(
                    f"Dataset '{filename}' ({total_records:,} baris) berhasil diunggah DAN model baru {new_model.version} "
                    f"berhasil dilatih (R²={r2_pct}%, MAE={mae_formatted}). "
                    f"Silakan tinjau di tab 'Model Registry' untuk mengaktifkannya.",
                    "success",
                )
        except Exception as train_err:
            logger.warning(f"Gagal melakukan auto-retraining: {train_err}")
            flash(
                f"Dataset '{filename}' berhasil diunggah ({total_records:,} baris data, {total_locations} wilayah), namun pelatihan model otomatis gagal: {str(train_err)}",
                "warning",
            )
    except ValueError as e:
        db.session.rollback()
        if os.path.exists(file_path):
            os.remove(file_path)
        flash(str(e), "danger")
    except Exception as e:
        db.session.rollback()
        if os.path.exists(file_path):
            os.remove(file_path)
        flash(f"Gagal memproses unggahan dataset: {str(e)}", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/quick-predict", methods=["POST"])
@admin_login_required
def quick_predict():
    """Simulasi inferensi langsung dari dashboard untuk demonstrasi fungsional."""
    start_time = time.time()
    city = request.form.get("city", "").strip()
    district = request.form.get("district", "").strip()

    if not city or not district:
        first_loc = MasterLocation.query.first()
        if first_loc:
            city = city or first_loc.city
            district = district or first_loc.district
    
    try:
        surface_area = float(request.form.get("surface_area", 120.0))
        building_area = float(request.form.get("building_area", 140.0))
        bed = int(request.form.get("bed", 3))
        bath = int(request.form.get("bath", 2))
        carport = int(request.form.get("carport", 1))
    except (ValueError, TypeError):
        flash("Masukan parameter luas fisik atau fasilitas numerik tidak valid.", "danger")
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
            f"Inferensi Model Sukses — Estimasi properti di {district}, {city}: "
            f"Rp {calculated_price:,.2f} (Latensi: {elapsed_ms} ms, Versi: {model_ver}). Catatan telemetri tersimpan.",
            "success",
        )
    except Exception as e:
        db.session.rollback()
        flash(f"Gagal mencatat log inferensi: {str(e)}", "danger")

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
        mae_val = eval_data["Testing"]["Mean absolute error"]
        rmse_val = eval_data["Testing"]["Root mean squared error"]
        status_note = "LANGSUNG DIAKTIFKAN" if activate else "STANDBY (siap diaktifkan di tab Model Registry)"
        msg = (
            f"Pelatihan ulang model sukses! Model {new_model.version} berhasil dibuat "
            f"(R²={r2_pct}%, MAE={mae_val:.4f}, RMSE={rmse_val:.4f}) — Status: {status_note}."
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
    except Exception as e:
        logger.error(f"Gagal mengeksekusi retraining model: {e}")
        if request.is_json:
            return jsonify({
                "status": "error",
                "message": f"Gagal melatih model: {str(e)}"
            }), 500
        flash(f"Gagal melakukan pelatihan ulang model: {str(e)}", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/switch-model/<uuid:model_id>", methods=["POST"])
@admin_login_required
def switch_model(model_id):
    """Mengubah status model aktif produksi."""
    target_model = db.session.get(MLModel, model_id)
    if not target_model:
        flash("Model ML tidak ditemukan pada registri.", "danger")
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

        flash(f"Model aktif berhasil dialihkan ke: {target_model.model_name} ({target_model.version}).", "success")
    except Exception as e:
        db.session.rollback()
        flash(f"Gagal mengalihkan model produksi: {str(e)}", "danger")

    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/delete-model/<uuid:model_id>", methods=["POST"])
@admin_login_required
def delete_model(model_id):
    """Menghapus model ML non-utama dan membersihkan artefak serta dataset terkait (Opsi B)."""
    target_model = db.session.get(MLModel, model_id)
    if not target_model:
        flash("Model ML tidak ditemukan pada registri.", "danger")
        return redirect(url_for("admin.dashboard"))

    if target_model.version in ["v1.0.0", "v1.0"]:
        flash("Model utama (v1.0.0) tidak dapat dihapus demi menjaga stabilitas sistem.", "warning")
        return redirect(url_for("admin.dashboard"))

    if target_model.is_active:
        flash("Model yang sedang aktif tidak dapat dihapus. Silakan alihkan ke model lain terlebih dahulu.", "warning")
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
        used_by_others = set()
        for other in MLModel.query.filter(MLModel.id != target_model.id).all():
            other_slug = other.version.replace(".", "_")
            other_ev = os.path.join(artefact_dir, f"hasil_xgb_{other_slug}.pkl")
            if os.path.exists(other_ev):
                try:
                    import joblib
                    ev_o = joblib.load(other_ev)
                    if ev_o.get("Dataset_File"):
                        used_by_others.add(ev_o["Dataset_File"])
                except Exception:
                    pass

        for ds_name in dict.fromkeys(candidates_to_clean):
            if ds_name in ["jakarta_house_v3.csv", "jakarta_house_master.csv"] or ds_name in used_by_others:
                continue
            ds_path = os.path.join(upload_dir, ds_name)
            if os.path.exists(ds_path):
                try:
                    os.remove(ds_path)
                except OSError as err:
                    logger.warning(f"Gagal menghapus berkas dataset {ds_path}: {err}")
            meta = DatasetMetadata.query.filter_by(file_name=ds_name).first()
            if meta:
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

        flash(f"Model {model_name} ({model_version}) beserta artefak dan data terkait berhasil dihapus.", "success")
    except Exception as e:
        db.session.rollback()
        logger.error(f"Gagal menghapus model {model_version}: {e}")
        flash(f"Gagal menghapus model: {str(e)}", "danger")

    return redirect(url_for("admin.dashboard"))
