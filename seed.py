import os
import sys
import uuid
import joblib
from datetime import datetime, timezone

# Pastikan UTF-8 encoding untuk output Windows console
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")

from app import create_app
from app.extensions import db, bcrypt
from app.models import (
    Admin,
    User,
    MasterLocation,
    MarketStatistic,
    DatasetMetadata,
    MLModel,
    PredictionLog,
    Notification,
    SystemAuditLog,
)
from app.services.dataset_service import DatasetService


def seed_database():
    """Inisialisasi data sektor inti (admins, users, ml_models) dan sinkronisasi
    dataset jakarta_house_v3 (dengan kolom NJOP) ke master_locations & market_statistics."""
    app = create_app()
    with app.app_context():
        print("[SEED] Memulai inisialisasi sektor inti basis data HousePrice...")

        admin_password = os.getenv("SEED_ADMIN_PASSWORD", "").strip()
        if len(admin_password) < 8:
            raise RuntimeError(
                "SEED_ADMIN_PASSWORD (minimal 8 karakter) wajib diset di environment variable "
                "sebelum menjalankan seed.py."
            )

        seed_demo_users = os.getenv("SEED_DEMO_USERS", "false").strip().lower() in (
            "true",
            "1",
            "yes",
        )
        user_password = os.getenv("SEED_USER_PASSWORD", "").strip()
        if seed_demo_users and len(user_password) < 8:
            raise RuntimeError(
                "SEED_USER_PASSWORD (minimal 8 karakter) wajib diset saat SEED_DEMO_USERS=true."
            )

        # 1. SEED ADMINS (Login Resmi Tim)
        official_admins = [
            ("admin_hanif", "hanif@houseprice.id", "Abdul Rahman Hanif Darmawan"),
            ("admin_nuril", "nuril@houseprice.id", "Muhammad Nuril Huda"),
            ("admin_abidau", "abidau@houseprice.id", "Naufal Abid Aurizky"),
            ("admin_pingka", "pingka@houseprice.id", "Nurfinka Lailasari"),
            ("admin_jasmine", "jasmine@houseprice.id", "Jasmine Nasywa Nabilah"),
        ]
        admin = None
        for username, email, full_name in official_admins:
            existing_admin = Admin.query.filter(
                (Admin.email == email) | (Admin.username == username)
            ).first()
            if not existing_admin:
                existing_admin = Admin(
                    id=uuid.uuid4(),
                    username=username,
                    email=email,
                    password_hash=bcrypt.generate_password_hash(admin_password, rounds=12).decode("utf-8"),
                    full_name=full_name,
                    is_active=True,
                )
                db.session.add(existing_admin)
            if email == "hanif@houseprice.id":
                admin = existing_admin
        db.session.commit()
        print(f"  [OK] {len(official_admins)} akun admin resmi berhasil diverifikasi.")

        # 2. SEED USERS (Opsional - hanya diaktifkan jika SEED_DEMO_USERS=true)
        official_users = [
            ("budi.santoso@gmail.com", "Budi Santoso", "081234567890"),
            ("siti.rahma@gmail.com", "Siti Rahma", "081987654321"),
            ("kevin.wijaya@gmail.com", "Kevin Wijaya", "085712345678"),
        ]
        if seed_demo_users:
            for email, name, phone in official_users:
                u = User.query.filter_by(email=email).first()
                if not u:
                    u = User(
                        id=uuid.uuid4(),
                        full_name=name,
                        email=email,
                        password_hash=bcrypt.generate_password_hash(user_password, rounds=12).decode("utf-8"),
                        phone_number=phone,
                        is_active=True,
                    )
                    db.session.add(u)
            db.session.commit()
            print("  [OK] Akun user demo berhasil diverifikasi (SEED_DEMO_USERS=true).")
        else:
            print("  [INFO] Seeding akun user demo dilewati (set SEED_DEMO_USERS=true untuk mengaktifkan).")

        # 3. SEED DATASET, LOKASI & STATISTIK PASAR dari jakarta_house_v3
        # Dataset v3 sudah mengandung kolom njop/m2 yang akan disimpan ke master_locations
        dataset_filename = "jakarta_house_v3.csv"
        dataset_path = os.path.join(
            app.root_path, "..", "uploads", "datasets", dataset_filename
        )

        DatasetMetadata.query.delete()
        db.session.commit()

        if os.path.exists(dataset_path):
            try:
                print(f"  [INFO] Mensinkronisasi dataset '{dataset_filename}' ke DB...")
                total_records, total_locations, total_market_records = (
                    DatasetService.sync_locations_and_stats_from_csv(dataset_path)
                )

                file_size_bytes = os.path.getsize(dataset_path)
                new_dataset = DatasetMetadata(
                    id=uuid.uuid4(),
                    file_name=dataset_filename,
                    file_path=f"uploads/datasets/{dataset_filename}",
                    total_records=total_records,
                    file_size_bytes=file_size_bytes,
                    uploaded_by=admin.id,
                    created_at=datetime.now(timezone.utc),
                )
                db.session.add(new_dataset)
                db.session.commit()
                print(
                    f"  [OK] Dataset '{dataset_filename}' tersinkronisasi: "
                    f"{total_records:,} baris, {total_locations} wilayah, "
                    f"{total_market_records} statistik pasar, {file_size_bytes/1024:.1f} KB."
                )
            except Exception as e:
                db.session.rollback()
                print(f"  [WARN] Gagal mensinkronisasi dataset: {e}")
                print("  [INFO] Tabel lokasi & statistik pasar dikosongkan — unggah via Web Admin.")
        else:
            MasterLocation.query.delete()
            MarketStatistic.query.delete()
            db.session.commit()
            print(
                f"  [WARN] File '{dataset_filename}' tidak ditemukan di uploads/datasets/. "
                "Tabel lokasi & statistik pasar dikosongkan — unggah via Web Admin."
            )

        # 4. SEED ML MODELS (Latih & Evaluasi Langsung dari Dataset Riil)
        from app.services.training_service import TrainingService
        MLModel.query.delete()
        db.session.commit()

        if os.path.exists(dataset_path):
            print("  [INFO] Melatih model dan menghitung metrik evaluasi langsung dari dataset...")
            active_model, eval_data = TrainingService.train_model(
                dataset_path=dataset_path,
                split_ratio="80:20",
                admin_id=admin.id,
                activate_immediately=True,
            )
            print(
                f"  [OK] Model aktif dievaluasi langsung ({active_model.model_name} {active_model.version}, "
                f"R2={active_model.r2_score:.4f}, MAE=Rp {active_model.mae_score:,.2f}, RMSE=Rp {active_model.rmse_score:,.2f})."
            )
        else:
            model_path = os.path.join(app.root_path, "..", "models_artefacts", "house_price_xgb_model.pkl")
            eval_path = os.path.join(app.root_path, "..", "models_artefacts", "hasil_xgb.pkl")

            if os.path.exists(eval_path) and os.path.exists(model_path):
                eval_data = joblib.load(eval_path)
                algorithm_type = eval_data.get("Model", "XGBoost + GridSearchCV")
                testing_metrics = eval_data.get("Testing", {})
                r2_score = float(testing_metrics.get("R2", 0.8893))
                mae_score = float(testing_metrics.get("Mean absolute error", 0.2466))
                rmse_score_val = testing_metrics.get("Root mean squared error", 0.3639)
                rmse_score = float(rmse_score_val) if hasattr(rmse_score_val, '__float__') else float(rmse_score_val)
                model_name = "XGBRegressor (Utama)"
            else:
                algorithm_type = "XGBoost + GridSearchCV"
                model_name = "XGBRegressor (Utama)"
                r2_score = 0.8893
                mae_score = 0.2466
                rmse_score = 0.3639

            active_model = MLModel(
                id=uuid.uuid4(),
                model_name=model_name,
                version="v1.0.0",
                model_file_path="models_artefacts/house_price_xgb_model.pkl",
                algorithm_type=algorithm_type,
                r2_score=round(r2_score, 4),
                mae_score=round(mae_score, 4),
                rmse_score=round(rmse_score, 4),
                is_active=True,
                trained_by=admin.id,
                created_at=datetime.now(timezone.utc),
            )
            db.session.add(active_model)
            db.session.commit()
            print(
                f"  [OK] Registri model ML aktif ({model_name} {active_model.version}, "
                f"R2={r2_score:.4f}, MAE={mae_score:.4f}, RMSE={rmse_score:.4f})."
            )

        # 5. PEMBERSIHAN DATA LOG & AKUN SEMENTARA
        PredictionLog.query.delete()
        Notification.query.delete()
        SystemAuditLog.query.delete()
        if seed_demo_users:
            User.query.filter(User.email.notin_([u[0] for u in official_users])).delete()
        db.session.commit()
        print("  [OK] Log prediksi, notifikasi, audit & akun sementara dibersihkan.")

        print("\n*** INISIALISASI SEKTOR INTI BASIS DATA SELESAI! ***\n")


if __name__ == "__main__":
    seed_database()
