import pandas as pd
from app.extensions import db
from app.models import MasterLocation, MarketStatistic


class DatasetService:
    """Layanan pemrosesan berkas CSV dataset dan sinkronisasi lokasi & statistik pasar."""

    REQUIRED_BASE_COLUMNS = ("price", "city", "district")
    _BINARY_SIGNATURES = (
        b"PK\x03\x04",      # ZIP / XLSX / DOCX
        b"\xd0\xcf\x11\xe0",  # Legacy XLS / OLE2
        b"%PDF",
        b"\x89PNG",
        b"\xff\xd8\xff",
    )

    @classmethod
    def read_csv_safe(cls, file_path: str) -> pd.DataFrame:
        """Membaca berkas CSV secara aman dengan deteksi file biner dan fallback encoding."""
        with open(file_path, "rb") as f:
            head = f.read(4096)

        if not head.strip():
            raise ValueError("Berkas CSV kosong.")

        if any(head.startswith(sig) for sig in cls._BINARY_SIGNATURES) or b"\x00" in head:
            raise ValueError(
                "Berkas bukan CSV valid (terdeteksi file biner/Excel). Simpan ulang sebagai CSV UTF-8."
            )

        last_err = None
        for encoding in ("utf-8", "utf-8-sig", "cp1252", "latin-1"):
            try:
                return pd.read_csv(file_path, encoding=encoding)
            except pd.errors.EmptyDataError:
                raise ValueError("Berkas CSV kosong atau tidak memiliki header.")
            except (UnicodeDecodeError, pd.errors.ParserError) as err:
                last_err = err
                continue

        raise ValueError(
            f"Berkas CSV rusak atau tidak dapat dibaca ({type(last_err).__name__}). Pastikan formatnya CSV UTF-8."
        )

    _DISTRICT_ALIASES = {"Setiabudi": "Setia Budi"}

    @classmethod
    def normalize_location_pair(cls, city: str, district: str) -> tuple[str, str]:
        """Menghapus spasi berlebih dan menyamakan variasi ejaan nama kecamatan resmi."""
        c = (city or "").strip()
        d = (district or "").strip()
        d = cls._DISTRICT_ALIASES.get(d, d)
        return c, d

    @classmethod
    def normalize_location_names(cls, df: pd.DataFrame) -> pd.DataFrame:
        """Menghapus spasi berlebih pada city/district dan menyamakan variasi nama kecamatan resmi."""
        cleaned = df.copy()
        if "city" in cleaned.columns:
            cleaned["city"] = cleaned["city"].where(cleaned["city"].isna(), cleaned["city"].astype(str).str.strip())
        if "district" in cleaned.columns:
            cleaned["district"] = (
                cleaned["district"]
                .where(cleaned["district"].isna(), cleaned["district"].astype(str).str.strip())
                .replace(cls._DISTRICT_ALIASES)
            )
        return cleaned

    @staticmethod
    def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
        """Menyamakan variasi penamaan kolom fitur antara skema dataset asli dan backend."""
        df = df.copy()
        df.columns = [str(col).strip() for col in df.columns]

        alias_pairs = [
            ("surface_area", "land_area"),
            ("building_area", "building_area"),
            ("bed", "bed_rooms"),
            ("bath", "bath_rooms"),
        ]
        for primary, alias in alias_pairs:
            if primary not in df.columns and alias in df.columns:
                df[primary] = df[alias]

        return df

    @classmethod
    def validate_and_clean_csv(cls, file_path: str) -> tuple[pd.DataFrame, int]:
        """Membaca dan memvalidasi berkas CSV properti tanpa mengubah tabel DB."""
        df = cls.read_csv_safe(file_path)
        total_rows = int(len(df))
        if total_rows == 0:
            raise ValueError("Berkas CSV kosong atau tidak memiliki baris data.")

        df = cls._normalize_columns(df)
        missing_cols = [
            col for col in (*cls.REQUIRED_BASE_COLUMNS, "surface_area", "building_area")
            if col not in df.columns
        ]
        if missing_cols:
            raise ValueError(
                f"Kolom wajib dataset tidak lengkap: {', '.join(missing_cols)}. "
                "Pastikan CSV memuat price, surface_area (atau land_area), building_area, district, dan city."
            )

        for num_col in ("price", "surface_area", "building_area"):
            df[num_col] = pd.to_numeric(df[num_col], errors="coerce")

        # Deteksi kolom NJOP (opsional, hadir di jakarta_house_v3)
        if "njop/m2" in df.columns:
            df["njop/m2"] = pd.to_numeric(df["njop/m2"], errors="coerce")

        df = cls.normalize_location_names(df)
        df["city"] = df["city"].astype(str).str.slice(0, 50)
        df["district"] = df["district"].astype(str).str.slice(0, 50)

        df_clean = df.dropna(subset=["price", "surface_area", "building_area", "city", "district"]).copy()
        df_clean = df_clean[
            (df_clean["city"] != "")
            & (df_clean["city"].str.lower() != "nan")
            & (df_clean["district"] != "")
            & (df_clean["district"].str.lower() != "nan")
            & (df_clean["price"] >= 0)
            & (df_clean["surface_area"] > 0)
            & (df_clean["surface_area"] < 1_000_000)
            & (df_clean["building_area"] > 0)
            & (df_clean["building_area"] < 1_000_000)
        ].copy()

        if df_clean.empty:
            raise ValueError(
                "Tidak ada baris data valid setelah penyaringan nilai kosong atau luas <= 0."
            )

        df_clean["price_per_sqm"] = df_clean["price"] / df_clean["surface_area"]
        return df_clean, total_rows

    @classmethod
    def validate_csv(cls, file_path: str) -> tuple[int, int, int]:
        """Memvalidasi berkas CSV dan menghitung ringkasan lokasi/pasar tanpa mengubah DB."""
        df_clean, total_rows = cls.validate_and_clean_csv(file_path)
        total_locations = int(len(df_clean[["city", "district"]].drop_duplicates()))
        total_cities = int(df_clean["city"].nunique())
        return total_rows, total_locations, total_cities + total_locations

    @classmethod
    def sync_locations_and_stats_from_csv(cls, file_path: str) -> tuple[int, int, int]:
        """
        Membaca CSV properti (jakarta_house_v3 atau format sebelumnya), memvalidasi
        kolom wajib, lalu menyinkronkan tabel `master_locations` (termasuk kolom
        njop_per_m2 jika tersedia) dan `market_statistics` di PostgreSQL.

        Returns:
            Tuple (total_rows, total_locations, total_market_records)
        """
        df_clean, total_rows = cls.validate_and_clean_csv(file_path)
        has_njop = "njop/m2" in df_clean.columns

        # --- Sinkronisasi master_locations ---
        # Hitung median njop/m2 per kombinasi city+district dari baris yang valid
        njop_map: dict[tuple[str, str], float | None] = {}
        if has_njop:
            df_njop_valid = df_clean[df_clean["njop/m2"].notna()].copy()
            if not df_njop_valid.empty:
                njop_agg = (
                    df_njop_valid
                    .groupby(["city", "district"], as_index=False)["njop/m2"]
                    .median()
                )
                for _, row in njop_agg.iterrows():
                    njop_map[(row["city"], row["district"])] = float(row["njop/m2"])

        locations_df = (
            df_clean[["city", "district"]]
            .drop_duplicates()
            .sort_values(by=["city", "district"])
        )
        MasterLocation.query.delete()
        for _, row in locations_df.iterrows():
            njop_val = njop_map.get((row["city"], row["district"]))
            db.session.add(
                MasterLocation(
                    city=row["city"],
                    district=row["district"],
                    njop_per_m2=round(njop_val, 2) if njop_val is not None else None,
                    is_active=True,
                )
            )

        # --- Sinkronisasi market_statistics (agregasi kota & kecamatan) ---
        MarketStatistic.query.delete()
        city_stats = df_clean.groupby("city", as_index=False).agg(
            avg_price=("price", "mean"),
            avg_price_per_sqm=("price_per_sqm", "mean"),
            avg_surface_area=("surface_area", "mean"),
            avg_building_area=("building_area", "mean"),
            total_properties=("price", "count"),
        )
        for _, r in city_stats.iterrows():
            db.session.add(
                MarketStatistic(
                    city=r["city"],
                    district=None,
                    avg_price=round(float(r["avg_price"]), 2),
                    avg_price_per_sqm=round(float(r["avg_price_per_sqm"]), 2),
                    avg_surface_area=round(float(r["avg_surface_area"]), 2),
                    avg_building_area=round(float(r["avg_building_area"]), 2),
                    total_properties=int(r["total_properties"]),
                )
            )

        district_stats = df_clean.groupby(["city", "district"], as_index=False).agg(
            avg_price=("price", "mean"),
            avg_price_per_sqm=("price_per_sqm", "mean"),
            avg_surface_area=("surface_area", "mean"),
            avg_building_area=("building_area", "mean"),
            total_properties=("price", "count"),
        )
        for _, r in district_stats.iterrows():
            db.session.add(
                MarketStatistic(
                    city=r["city"],
                    district=r["district"],
                    avg_price=round(float(r["avg_price"]), 2),
                    avg_price_per_sqm=round(float(r["avg_price_per_sqm"]), 2),
                    avg_surface_area=round(float(r["avg_surface_area"]), 2),
                    avg_building_area=round(float(r["avg_building_area"]), 2),
                    total_properties=int(r["total_properties"]),
                )
            )

        total_locations = int(len(locations_df))
        total_market_records = int(len(city_stats) + len(district_stats))
        return total_rows, total_locations, total_market_records
