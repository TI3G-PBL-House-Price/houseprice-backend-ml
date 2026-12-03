import os
import re
import uuid
import logging
from datetime import datetime, timezone
import numpy as np
import pandas as pd
import joblib
from sklearn.model_selection import train_test_split
from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import OneHotEncoder
from sklearn.pipeline import Pipeline
from sklearn.metrics import r2_score, mean_absolute_error, mean_squared_error, root_mean_squared_error
from xgboost import XGBRegressor

from flask import current_app
from app.extensions import db
from app.models.ml import MLModel, DatasetMetadata
from app.models.user import Admin
from app.models.log import SystemAuditLog
from app.services.dataset_service import DatasetService
from app.services.ml_service import MLService

logger = logging.getLogger(__name__)


class TrainingService:
    @staticmethod
    def _parse_split_ratio(split_ratio_str: str) -> float:
        """Konversi string rasio misal '80:20' menjadi test_size float (0.20)."""
        try:
            parts = split_ratio_str.split(":")
            if len(parts) == 2:
                train_part = float(parts[0].strip())
                test_part = float(parts[1].strip())
                total = train_part + test_part
                if total > 0:
                    return round(test_part / total, 2)
        except Exception:
            pass
        return 0.20

    @staticmethod
    def _generate_next_version() -> str:
        """Menghasilkan nomor versi semantik berikutnya berdasarkan model yang ada di DB."""
        models = MLModel.query.all()
        versions = []
        for m in models:
            match = re.search(r"v?(\d+)\.(\d+)\.?(\d*)", m.version or "")
            if match:
                major = int(match.group(1))
                minor = int(match.group(2))
                patch = int(match.group(3)) if match.group(3) else 0
                versions.append((major, minor, patch))

        if not versions:
            return "v1.0.0"

        versions.sort(reverse=True)
        latest_major, latest_minor, latest_patch = versions[0]
        # Naikkan minor version
        return f"v{latest_major}.{latest_minor + 1}.0"

    @classmethod
    def resolve_model_dataset_path(cls, model_obj=None) -> str | None:
        """Menentukan path berkas CSV dataset yang menjadi dasar sebuah model ML."""
        upload_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "uploads", "datasets"))
        artefact_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "models_artefacts"))
        base_v3_path = os.path.join(upload_dir, "jakarta_house_v3.csv")

        if model_obj is None:
            model_obj = MLModel.query.filter_by(is_active=True).first()

        if model_obj is not None:
            ver = model_obj.version or ""
            ver_slug = ver.replace(".", "_")
            if ver in ["v1.0.0", "v1.0"]:
                if os.path.exists(base_v3_path):
                    return base_v3_path
            else:
                # Prioritaskan Dataset_File resmi dari metadata evaluasi model ini
                eval_file = os.path.join(artefact_dir, f"hasil_xgb_{ver_slug}.pkl")
                if os.path.exists(eval_file):
                    try:
                        ev = joblib.load(eval_file)
                        ds_name = ev.get("Dataset_File")
                        if ds_name:
                            cand = os.path.join(upload_dir, ds_name)
                            if os.path.exists(cand):
                                return cand
                    except Exception:
                        pass

                ver_master = os.path.join(upload_dir, f"jakarta_house_master_{ver_slug}.csv")
                if os.path.exists(ver_master):
                    return ver_master

        master_path = os.path.join(upload_dir, "jakarta_house_master.csv")
        if os.path.exists(base_v3_path):
            return base_v3_path
        if os.path.exists(master_path):
            return master_path
        return None

    @staticmethod
    def _resolve_base_raw_rows(base_model=None, base_file: str = None) -> int:
        """Mengembalikan total baris mentah (sebelum deduplikasi) milik model/dataset acuan."""
        artefact_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "models_artefacts"))
        if base_model is None:
            base_model = MLModel.query.filter_by(is_active=True).first()

        if base_model is not None:
            ver = base_model.version or ""
            ver_slug = ver.replace(".", "_")
            eval_candidates = (
                [os.path.join(artefact_dir, "hasil_xgb.pkl")]
                if ver in ["v1.0.0", "v1.0"]
                else [os.path.join(artefact_dir, f"hasil_xgb_{ver_slug}.pkl")]
            )
            for ev_path in eval_candidates:
                if os.path.exists(ev_path):
                    try:
                        ev = joblib.load(ev_path)
                        if ev.get("Raw_Dataset_Rows"):
                            return int(ev["Raw_Dataset_Rows"])
                    except Exception:
                        pass

        if base_file and os.path.exists(base_file):
            try:
                return int(len(DatasetService.read_csv_safe(base_file)))
            except Exception:
                pass
        return 0

    @staticmethod
    def _should_persist_master(master_path: str, base_v3_path: str, new_dataset_path: str | None, has_new_dataset: bool, combined_df: pd.DataFrame) -> bool:
        """Menentukan apakah dataset hasil gabungan perlu disimpan ke berkas master baru."""
        is_base_v3 = os.path.abspath(master_path) == os.path.abspath(base_v3_path)
        is_same_as_new = bool(new_dataset_path and os.path.abspath(master_path) == os.path.abspath(new_dataset_path))
        return (
            not combined_df.empty
            and not is_base_v3
            and not is_same_as_new
            and (has_new_dataset or not os.path.exists(master_path))
        )

    @classmethod
    def get_or_combine_dataset(
        cls,
        new_dataset_path: str = None,
        base_dataset_path: str = None,
        target_version: str = None,
        base_model=None,
        combine_with_base: bool = True,
        persist_combined: bool = True,
    ) -> tuple[pd.DataFrame, int, int, str, int, int, int]:
        """
        Menggabungkan dataset acuan dari model yang dipilih (Data Lama) dengan dataset baru (Data Baru),
        atau hanya memakai dataset baru saja bila combine_with_base=False.
        """
        upload_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "uploads", "datasets"))
        os.makedirs(upload_dir, exist_ok=True)
        base_v3_path = os.path.join(upload_dir, "jakarta_house_v3.csv")

        if not combine_with_base and new_dataset_path:
            base_file = None
        else:
            if base_model is None:
                base_model = MLModel.query.filter_by(is_active=True).first()

            # 1. Tentukan berkas acuan data lama dari model aktif/terpilih
            if base_dataset_path and os.path.exists(base_dataset_path):
                base_file = base_dataset_path
            else:
                base_file = cls.resolve_model_dataset_path(base_model)
                if not base_file and os.path.exists(base_v3_path):
                    base_file = base_v3_path

        column_map = {
            "surface_area": "land_area",
            "surface": "land_area",
            "land": "land_area",
            "bed": "bed_rooms",
            "bath": "bath_rooms",
            "building": "building_area",
            "njop": "njop/m2",
            "njop_per_m2": "njop/m2",
        }

        def _prepare_df(raw_df: pd.DataFrame) -> pd.DataFrame:
            prepared = raw_df.copy()
            prepared.columns = [str(c).strip() for c in prepared.columns]
            prepared = prepared.drop(columns=["index"], errors="ignore")
            prepared = prepared.rename(columns={k: v for k, v in column_map.items() if k in prepared.columns})
            return prepared.drop_duplicates().reset_index(drop=True)

        # 2. Muat & bersihkan data acuan lama dari model terpilih
        if base_file and os.path.exists(base_file):
            raw_base_df = DatasetService.read_csv_safe(base_file)
            raw_base_count = cls._resolve_base_raw_rows(base_model, base_file) or len(raw_base_df)
            df_base = _prepare_df(raw_base_df)
            base_count = len(df_base)
        else:
            df_base = pd.DataFrame()
            base_count = 0
            raw_base_count = 0

        # 3. Muat data baru jika diberikan dan gabungkan dengan data acuan model terpilih
        has_new_dataset = False
        raw_new_count = 0
        if new_dataset_path and os.path.exists(new_dataset_path):
            abs_new_path = os.path.abspath(new_dataset_path)
            abs_base_path = os.path.abspath(base_file) if base_file else ""
            same_path_or_bytes = abs_new_path == abs_base_path
            if not same_path_or_bytes and base_file and os.path.exists(base_file):
                try:
                    if os.path.getsize(new_dataset_path) == os.path.getsize(base_file):
                        with open(new_dataset_path, "rb") as f_new, open(base_file, "rb") as f_base:
                            same_path_or_bytes = f_new.read() == f_base.read()
                except OSError:
                    pass

            if same_path_or_bytes:
                combined_df = df_base.copy()
                added_count = 0
            else:
                has_new_dataset = True
                raw_new_df = DatasetService.read_csv_safe(new_dataset_path)
                raw_new_count = len(raw_new_df)
                df_new = _prepare_df(raw_new_df)

                if df_base.empty:
                    combined_df = df_new.copy()
                    added_count = len(df_new)
                else:
                    # Gabungkan Data Model Terpilih + Data Baru lalu deduplikasi (02_preprocessing.ipynb Cell 7)
                    combined_df = pd.concat([df_base, df_new], ignore_index=True)
                    combined_df = combined_df.drop_duplicates().reset_index(drop=True)
                    added_count = max(0, len(combined_df) - base_count)
        else:
            combined_df = df_base.copy()
            added_count = 0

        raw_total_count = raw_base_count + raw_new_count

        # Tentukan nama file gabungan: namadataawal+databaru.csv (misal jakarta_house_v3+jogja_house_dummy.csv)
        if has_new_dataset and base_file and os.path.exists(base_file):
            base_stem = os.path.splitext(os.path.basename(base_file))[0]
            new_stem = os.path.splitext(os.path.basename(new_dataset_path))[0]
            combined_stem = f"{base_stem}+{new_stem}"
            if len(combined_stem) > 200:
                combined_stem = combined_stem[:200]
            master_filename = f"{combined_stem}.csv"
        elif base_file and os.path.exists(base_file):
            master_filename = os.path.basename(base_file)
        elif new_dataset_path:
            master_filename = os.path.basename(new_dataset_path)
        else:
            ver_slug = target_version.replace(".", "_") if target_version else ""
            master_filename = (
                f"jakarta_house_master_{ver_slug}.csv"
                if target_version and target_version not in ["v1.0.0", "v1.0"]
                else "jakarta_house_master.csv"
            )

        master_path = os.path.join(upload_dir, master_filename)

        # 4. Simpan akumulasi terbaru ke berkas gabungan hanya jika diminta (train_model menulis setelah validasi & fit sukses)
        if persist_combined and cls._should_persist_master(
            master_path, base_v3_path, new_dataset_path, has_new_dataset, combined_df
        ):
            try:
                combined_df.to_csv(master_path, index=False)
                logger.info(f"[TRAINING] Dataset gabungan disimpan di {master_path}: {len(combined_df)} baris bersih ({raw_total_count} mentah).")
            except Exception as e:
                logger.warning(f"[TRAINING] Gagal menyimpan {master_path}: {e}")

        return combined_df, base_count, added_count, master_path, raw_base_count, raw_new_count, raw_total_count

    @classmethod
    def train_model(
        cls,
        dataset_path=None,
        split_ratio="80:20",
        admin_id=None,
        activate_immediately=False,
        base_dataset_path=None,
        combine_with_base: bool = True,
    ):
        """
        Melatih ulang model Machine Learning (XGBoost Regressor Pipeline)
        menggunakan gabungan dataset model aktif + data baru (atau hanya data baru bila combine_with_base=False),
        mengkalkulasi metrik evaluasi riil (R2, MAE, RMSE),
        menyimpan artefak biner .pkl, dan mendaftarkan model baru ke tabel ml_models.
        """
        # 1. Tentukan versi berikutnya lalu siapkan dataset latih (belum menulis ke disk sebelum lolos validasi & training)
        new_version = cls._generate_next_version()
        df, base_count, added_count, master_path, raw_base_count, raw_new_count, raw_total_count = cls.get_or_combine_dataset(
            new_dataset_path=dataset_path,
            base_dataset_path=base_dataset_path,
            target_version=new_version,
            combine_with_base=combine_with_base,
            persist_combined=False,
        )

        if df.empty:
            raise FileNotFoundError("Dataset CSV tidak ditemukan untuk pelatihan model.")

        raw_combined_for_save = df.copy()

        logger.info(
            f"[TRAINING] Memulai pelatihan model. Data lama: {base_count} baris, "
            f"Data baru: {added_count} baris, Total data: {len(df)} baris."
        )

        # 2. Standardisasi nama kolom & kelengkapan fitur (02_preprocessing.ipynb Cell 3 & 5)
        df = df.drop(columns=["index"], errors="ignore").copy()
        df.columns = [str(c).strip() for c in df.columns]
        column_map = {
            "bed": "bed_rooms",
            "bath": "bath_rooms",
            "surface_area": "land_area",
            "surface": "land_area",
            "land": "land_area",
            "building": "building_area",
            "njop": "njop/m2",
            "njop_per_m2": "njop/m2",
        }
        df = df.rename(columns={k: v for k, v in column_map.items() if k in df.columns})

        # Konversi tipe data numerik
        for col in ["price", "land_area", "building_area"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        # Imputasi missing value menggunakan median (sesuai 02_preprocessing.ipynb Cell 5)
        df["land_area"] = df["land_area"].fillna(df["land_area"].median())
        df["building_area"] = df["building_area"].fillna(df["building_area"].median())
        for c in ["bed_rooms", "bath_rooms", "carport"]:
            if c not in df.columns:
                df[c] = 1.0
            else:
                df[c] = pd.to_numeric(df[c], errors="coerce").fillna(1.0)

        # Deduplikasi baris setelah imputasi median (sesuai 02_preprocessing.ipynb Cell 7)
        df = df.drop_duplicates().reset_index(drop=True)

        if len(df) < 20:
            raise ValueError(f"Jumlah baris data valid tidak mencukupi untuk pelatihan model ({len(df)} baris, minimal 20 baris).")

        # 3. Penanganan kolom NJOP & Feature Engineering (sesuai 00_add_njop_variable.ipynb & 02_preprocessing.ipynb Cell 11)
        if "njop/m2" not in df.columns:
            logger.info("[TRAINING] Kolom 'njop/m2' tidak ada di CSV, mengkalkulasi dari master data / fallback...")
            def _get_njop(row):
                return MLService.get_njop_per_m2(str(row["city"]), str(row["district"]))
            df["njop/m2"] = df.apply(_get_njop, axis=1)
        else:
            df["njop/m2"] = pd.to_numeric(df["njop/m2"], errors="coerce")
            nan_njop = df["njop/m2"].isna()
            if nan_njop.any():
                df.loc[nan_njop, "njop/m2"] = df[nan_njop].apply(
                    lambda r: MLService.get_njop_per_m2(str(r["city"]), str(r["district"])), axis=1
                )

        # Total NJOP Tanah (Luas Tanah x NJOP per m2)
        df["total_njop_land"] = df["land_area"] * df["njop/m2"]

        # 4. Feature Selection & Target Transformation (sesuai 02_preprocessing.ipynb Cell 13 & 15)
        feature_cols = [
            "district", "city",
            "bed_rooms", "bath_rooms", "carport",
            "land_area", "building_area",
            "njop/m2", "total_njop_land"
        ]
        df = df.dropna(subset=["price", "district", "city", "land_area", "building_area", "njop/m2", "total_njop_land"])
        df = df[(df["price"] > 0) & (df["land_area"] > 0) & (df["building_area"] > 0)]

        X = df[feature_cols]
        # Menggunakan log1p(price) sebagai target distribusi normal
        y = np.log1p(df["price"].values)

        test_size = cls._parse_split_ratio(split_ratio)
        X_train, X_test, y_train, y_test = train_test_split(
            X, y, test_size=test_size, random_state=42, shuffle=True
        )

        # 5. Pipeline Preprocessing & Model XGBoost (sesuai 02_preprocessing.ipynb Cell 17 & xgboost.ipynb Cell 5)
        kolom_kategorikal = ["district", "city"]
        preprocessor = ColumnTransformer(
            transformers=[
                ("cat", OneHotEncoder(handle_unknown="ignore", sparse_output=False), kolom_kategorikal)
            ],
            remainder="passthrough"
        )

        # Parameter terbaik hasil GridSearchCV (xgboost.ipynb Cell 5 & output/hasil_xgb.pkl)
        model_pipeline = Pipeline(steps=[
            ("preprocessor", preprocessor),
            ("xgb", XGBRegressor(
                n_estimators=300,
                max_depth=5,
                learning_rate=0.05,
                subsample=0.8,
                colsample_bytree=1.0,
                gamma=0.1,
                min_child_weight=5,
                random_state=42,
                n_jobs=-1
            ))
        ])

        # 6. Training Pipeline
        model_pipeline.fit(X_train, y_train)

        # 7. Evaluasi pada Data Uji (Testing) (sesuai xgboost.ipynb Cell 3 & 7: hitung_metrik_jurnal)
        y_pred = model_pipeline.predict(X_test)
        n = len(y_test)
        jumlah_fitur_encoded = model_pipeline.named_steps["preprocessor"].transform(X_train).shape[1]

        r2 = float(r2_score(y_test, y_pred))
        mae_log = float(mean_absolute_error(y_test, y_pred))
        mse_log = float(mean_squared_error(y_test, y_pred))
        rmse_log = float(np.sqrt(mse_log))
        adj_r2 = float(1 - ((1 - r2) * (n - 1) / (n - jumlah_fitur_encoded - 1)))

        # Kalkulasi metrik riil langsung dalam skala Rupiah
        y_test_rp = np.expm1(y_test)
        y_pred_rp = np.expm1(y_pred)
        mae_rp = float(mean_absolute_error(y_test_rp, y_pred_rp))
        rmse_rp = float(np.sqrt(mean_squared_error(y_test_rp, y_pred_rp)))

        logger.info(
            f"[TRAINING] Evaluasi jurnal selesai: R2={r2:.4f}, Adj_R2={adj_r2:.4f}, "
            f"MAE=Rp {mae_rp:,.2f} (log: {mae_log:.4f}), "
            f"RMSE=Rp {rmse_rp:,.2f} (log: {rmse_log:.4f})"
        )

        # 8. Simpan Berkas Artefak Model (.pkl) ke berkas versi & pointer utama
        version_slug = new_version.replace(".", "_")
        artefact_dir = os.path.join(current_app.root_path, "..", "models_artefacts")
        os.makedirs(artefact_dir, exist_ok=True)

        # Berkas spesifik versi agar model lama TIDAK PERNAH tertimpa
        if new_version in ["v1.0.0", "v1.0"]:
            version_model_filename = "house_price_xgb_model.pkl"
            version_eval_filename = "hasil_xgb.pkl"
        else:
            version_model_filename = f"house_price_xgb_{version_slug}.pkl"
            version_eval_filename = f"hasil_xgb_{version_slug}.pkl"

        version_model_path = os.path.join(artefact_dir, version_model_filename)
        version_eval_path = os.path.join(artefact_dir, version_eval_filename)

        # Berkas umum (pointer aktif)
        default_model_filename = "house_price_xgb_model.pkl"
        default_eval_filename = "hasil_xgb.pkl"
        default_model_path = os.path.join(artefact_dir, default_model_filename)
        default_eval_path = os.path.join(artefact_dir, default_eval_filename)

        # Simpan berkas gabungan ke disk hanya setelah model selesai dilatih dan lolos seluruh validasi
        upload_dir = os.path.normpath(os.path.join(current_app.root_path, "..", "uploads", "datasets"))
        base_v3_path = os.path.join(upload_dir, "jakarta_house_v3.csv")
        has_new_file = bool(dataset_path and added_count > 0) or bool(
            dataset_path and os.path.basename(master_path) != os.path.basename(dataset_path)
        )
        if cls._should_persist_master(master_path, base_v3_path, dataset_path, has_new_file, raw_combined_for_save):
            try:
                raw_combined_for_save.to_csv(master_path, index=False)
                logger.info(f"[TRAINING] Dataset gabungan disimpan di {master_path}: {len(raw_combined_for_save)} baris bersih ({raw_total_count} mentah).")
            except Exception as e:
                logger.warning(f"[TRAINING] Gagal menyimpan {master_path}: {e}")

        # Simpan ke berkas model spesifik versi (jangan pernah timpa file utama v1.0.0 bila sudah ada)
        joblib.dump(model_pipeline, version_model_path)
        if not os.path.exists(default_model_path) and version_model_path != default_model_path:
            joblib.dump(model_pipeline, default_model_path)

        has_combined_master = (
            (base_count > 0 and dataset_path and os.path.abspath(dataset_path) != os.path.abspath(master_path))
            or added_count > 0
            or not dataset_path
        )
        dataset_used_name = (
            os.path.basename(master_path)
            if has_combined_master and os.path.exists(master_path)
            else (os.path.basename(dataset_path) if dataset_path else "jakarta_house_v3.csv")
        )

        eval_data = {
            "Model": "XGBoost + GridSearchCV",
            "Version": new_version,
            "Dataset_File": dataset_used_name,
            "Best_Params": {
                "xgb__n_estimators": 300,
                "xgb__max_depth": 5,
                "xgb__learning_rate": 0.05,
                "xgb__subsample": 0.8,
                "xgb__colsample_bytree": 1.0,
                "xgb__gamma": 0.1,
                "xgb__min_child_weight": 5,
            },
            "Split_Ratio": split_ratio,
            "Testing": {
                "R2": round(r2, 4),
                "Adjusted R2": round(adj_r2, 4),
                "Mean absolute error": round(mae_rp, 2),
                "Root mean squared error": round(rmse_rp, 2),
                "MAE_log": round(mae_log, 4),
                "MSE_log": round(mse_log, 4),
                "RMSE_log": round(rmse_log, 4),
            },
            "Total_Dataset_Rows": len(df),
            "Raw_Dataset_Rows": raw_total_count,
            "Train_Rows": len(X_train),
            "Test_Rows": len(X_test),
            "Trained_At": datetime.now(timezone.utc).isoformat(),
            "counts": {
                "base_count": base_count,
                "added_count": added_count,
                "total_count": len(df),
                "raw_base_count": raw_base_count,
                "raw_new_count": raw_new_count,
                "raw_total_count": raw_total_count,
            },
        }
        joblib.dump(eval_data, version_eval_path)
        if not os.path.exists(default_eval_path) and version_eval_path != default_eval_path:
            joblib.dump(eval_data, default_eval_path)

        # 9. Dapatkan Admin ID
        if admin_id is None:
            first_admin = Admin.query.first()
            admin_id = first_admin.id if first_admin else uuid.uuid4()
        elif isinstance(admin_id, str):
            admin_id = uuid.UUID(admin_id)

        # 10. Jika activate_immediately, nonaktifkan model lain terlebih dahulu
        if activate_immediately:
            MLModel.query.update({MLModel.is_active: False})
            db.session.flush()

        # 11. Daftarkan Model Baru ke Database dengan Hasil Evaluasi Langsung
        relative_model_path = f"models_artefacts/{version_model_filename}"
        new_model = MLModel(
            id=uuid.uuid4(),
            model_name="XGBRegressor (Utama)" if new_version in ["v1.0.0", "v1.0"] else "XGBRegressor (Retrained)",
            version=new_version,
            model_file_path=relative_model_path,
            algorithm_type="XGBoost Pipeline",
            r2_score=round(r2, 4),
            mae_score=round(mae_rp, 2),
            rmse_score=round(rmse_rp, 2),
            is_active=activate_immediately,
            trained_by=admin_id,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        db.session.add(new_model)

        # Catat metadata dataset gabungan untuk model retrained jika file gabungan terbentuk (selain berkas bawaan v3)
        if (
            (added_count > 0 or has_combined_master)
            and os.path.exists(master_path)
            and os.path.basename(master_path) != "jakarta_house_v3.csv"
            and new_version not in ["v1.0.0", "v1.0"]
        ):
            master_name = os.path.basename(master_path)
            existing_meta = DatasetMetadata.query.filter_by(file_name=master_name).first()
            master_size = os.path.getsize(master_path)
            if existing_meta:
                existing_meta.total_records = len(df)
                existing_meta.file_size_bytes = master_size
                existing_meta.file_path = f"uploads/datasets/{master_name}"
            else:
                db.session.add(
                    DatasetMetadata(
                        id=uuid.uuid4(),
                        file_name=master_name,
                        file_path=f"uploads/datasets/{master_name}",
                        total_records=len(df),
                        file_size_bytes=master_size,
                        uploaded_by=admin_id,
                        created_at=datetime.now(timezone.utc),
                    )
                )

        # 12. Catat Audit Log
        if added_count > 0:
            dataset_desc = f"gabungan data lama ({base_count:,} baris) + '{os.path.basename(dataset_path or 'baru')}' ({added_count:,} baris) = total {len(df):,} baris"
        else:
            dataset_desc = f"'{os.path.basename(dataset_path or 'master')}' ({len(df):,} baris)"

        audit = SystemAuditLog(
            id=uuid.uuid4(),
            admin_id=admin_id,
            action_type="MODEL_RETRAIN",
            module_name="ML_PIPELINE",
            description=(
                f"Retraining sukses: model {new_version} dilatih dari {dataset_desc} "
                f"(Split {split_ratio}) -> R²={r2*100:.2f}%, MAE=Rp {mae_rp:,.0f}, RMSE=Rp {rmse_rp:,.0f}"
            ),
            ip_address="127.0.0.1",
            user_agent="System ML Pipeline",
            created_at=datetime.now(timezone.utc),
        )
        db.session.add(audit)
        db.session.commit()

        if activate_immediately:
            MLService.reset_cache()

        return new_model, eval_data
