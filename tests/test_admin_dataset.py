import os
import io
import uuid
import pytest
from app.extensions import db
from app.models.ml import DatasetMetadata
from app.models.location import MasterLocation, MarketStatistic
from app.models.log import SystemAuditLog

TEST_ADMIN_PASSWORD = os.getenv("SEED_ADMIN_PASSWORD", "ci-test-admin-password")


def _snapshot_market_tables():
    """Menyimpan snapshot MasterLocation dan MarketStatistic sebelum pengujian."""
    locs = [
        {"city": loc.city, "district": loc.district, "is_active": loc.is_active}
        for loc in MasterLocation.query.all()
    ]
    stats = [
        {
            "city": st.city,
            "district": st.district,
            "avg_price": st.avg_price,
            "avg_price_per_sqm": st.avg_price_per_sqm,
            "avg_surface_area": st.avg_surface_area,
            "avg_building_area": st.avg_building_area,
            "total_properties": st.total_properties,
        }
        for st in MarketStatistic.query.all()
    ]
    return locs, stats


def _restore_market_tables(locs, stats):
    """Mengembalikan isi MasterLocation dan MarketStatistic ke kondisi sebelum pengujian."""
    MasterLocation.query.delete()
    MarketStatistic.query.delete()
    for loc in locs:
        db.session.add(MasterLocation(**loc))
    for st in stats:
        db.session.add(MarketStatistic(**st))
    db.session.commit()

def login_admin(client, identity="admin_hanif", password=None):
    """Helper untuk mengautentikasi sesi administrator."""
    resolved_password = password if password is not None else TEST_ADMIN_PASSWORD
    return client.post("/admin/login", data={
        "identity": identity,
        "password": resolved_password
    }, follow_redirects=True)


def test_admin_dashboard_renders_dataset_manager(client):
    """Memverifikasi tab Dataset Manager dan Pratinjau Tabular dirender pada dashboard."""
    login_admin(client)
    response = client.get("/admin/dashboard")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Dataset Manager" in html
    assert "PRATINJAU STRUKTUR DATA TABULAR" in html
    assert "UNGGAH DATASET CSV" in html


def test_admin_upload_dataset_success(client, app, ensure_retrain_dataset):
    """
    Memverifikasi unggah berkas CSV baru:
    - File tersimpan di uploads/datasets
    - Metadata tercatat di dataset_metadata
    - MasterLocation & MarketStatistic milik model aktif tetap terjaga
    - Audit log tercatat di system_audit_logs
    - Model baru hasil auto-retraining dibersihkan setelah pengujian
    """
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id) if orig_active else None
        v1_model = MLModel.query.filter_by(version="v1.0.0").first()
        v1_id = str(v1_model.id) if v1_model else None

    if v1_id and (not orig_active_id or orig_active_id != v1_id):
        client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)

    with app.app_context():
        from app.models.ml import MLModel
        existing_model_ids = {m.id for m in MLModel.query.all()}
        saved_locs, saved_stats = _snapshot_market_tables()

    csv_content = (
        b"price,bed,bath,carport,surface_area,building_area,district,city\n"
        b"7600000000.0,4.0,3.0,3.0,220.0,320.0,Menteng,Jakarta Pusat\n"
        b"38000000000,11,0,0,487,,Menteng,Jakarta Pusat\n"
        b"2650000000,3,2,1,110.0,120.0,Kebon Jeruk,Jakarta Barat\n"
    )
    unique_filename = f"upload_test_{uuid.uuid4().hex[:6]}.csv"
    data = {
        "dataset_file": (io.BytesIO(csv_content), unique_filename),
        "split_ratio": "80:20"
    }

    response = client.post(
        "/admin/dataset/upload",
        data=data,
        content_type="multipart/form-data",
        follow_redirects=True
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "berhasil diunggah" in html

    # Verifikasi record di database: pecahan mentah dihapus setelah digabung ke file awal+baru.csv
    expected_merged = f"jakarta_house_v3+{os.path.splitext(unique_filename)[0]}.csv"
    with app.app_context():
        from app.models.ml import MLModel
        assert DatasetMetadata.query.filter_by(file_name=unique_filename).first() is None
        uploaded_path = os.path.join(app.root_path, "..", "uploads", "datasets", unique_filename)
        assert not os.path.exists(uploaded_path)

        record = DatasetMetadata.query.filter_by(file_name=expected_merged).first()
        assert record is not None
        assert record.file_path == f"uploads/datasets/{expected_merged}"

        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Barat", district="Kebon Jeruk").first() is not None
        assert MarketStatistic.query.filter_by(city="Jakarta Pusat", district=None).first() is not None

        audit = SystemAuditLog.query.filter_by(action_type="DATASET_UPLOAD").order_by(SystemAuditLog.created_at.desc()).first()
        assert audit is not None
        assert unique_filename in audit.description

        new_models = [m for m in MLModel.query.all() if m.id not in existing_model_ids]
        new_model_ids = [str(m.id) for m in new_models]

    for mid in new_model_ids:
        client.post(f"/admin/delete-model/{mid}", follow_redirects=True)

    with app.app_context():
        # Cleanup berkas sementara dan record uji coba agar basis data & direktori tetap bersih
        uploaded_path = os.path.join(app.root_path, "..", "uploads", "datasets", unique_filename)
        if os.path.exists(uploaded_path):
            try:
                os.remove(uploaded_path)
            except OSError:
                pass
        rec = DatasetMetadata.query.filter_by(file_name=unique_filename).first()
        if rec:
            db.session.delete(rec)
        aud = SystemAuditLog.query.filter_by(id=audit.id).first()
        if aud:
            db.session.delete(aud)
        db.session.commit()
        _restore_market_tables(saved_locs, saved_stats)

    if orig_active_id and v1_id and orig_active_id != v1_id:
        client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)


def test_admin_upload_dataset_invalid_format(client):
    """Memverifikasi penolakan berkas non-CSV (ekstensi salah)."""
    login_admin(client)

    txt_content = b"This is not a CSV file"
    data = {
        "dataset_file": (io.BytesIO(txt_content), "invalid_file.txt"),
        "split_ratio": "80:20"
    }

    response = client.post(
        "/admin/dataset/upload",
        data=data,
        content_type="multipart/form-data",
        follow_redirects=True
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Format berkas tidak valid" in html


def test_admin_upload_binary_renamed_as_csv_rejected(client):
    """Memverifikasi penolakan berkas biner/Excel atau non-UTF-8 yang diubah ekstensinya menjadi .csv."""
    login_admin(client)

    fake_xlsx_bytes = b"PK\x03\x04\x14\x00\x06\x00\x08\x00\x00\x00!\x00\x00\xc7\x90\x00\x00\x00"
    data = {
        "dataset_file": (io.BytesIO(fake_xlsx_bytes), "renamed_excel.csv"),
        "split_ratio": "80:20",
    }

    response = client.post(
        "/admin/dataset/upload",
        data=data,
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert "Berkas bukan CSV valid" in html
    assert "codec can't decode" not in html


def test_admin_upload_dataset_unauthorized(client):
    """Memverifikasi endpoint unggah dataset memproteksi akses tanpa sesi login."""
    # Tanpa login
    data = {
        "dataset_file": (io.BytesIO(b"a,b,c\n1,2,3\n"), "test.csv")
    }
    response = client.post(
        "/admin/dataset/upload",
        data=data,
        content_type="multipart/form-data"
    )
    # Redirect ke /admin/login
    assert response.status_code == 302
    assert "/admin/login" in response.headers["Location"]


@pytest.fixture
def ensure_retrain_dataset(app):
    """Menjamin dataset minimal (>= 20 baris) tersedia saat pengujian retrain di CI dan memulihkan state setelah selesai."""
    upload_dir = os.path.normpath(os.path.join(app.root_path, "..", "uploads", "datasets"))
    artefact_dir = os.path.normpath(os.path.join(app.root_path, "..", "models_artefacts"))
    v3_path = os.path.join(upload_dir, "jakarta_house_v3.csv")
    master_path = os.path.join(upload_dir, "jakarta_house_master.csv")
    model_bin = os.path.join(artefact_dir, "house_price_xgb_model.pkl")
    eval_bin = os.path.join(artefact_dir, "hasil_xgb.pkl")

    orig_model_bytes = open(model_bin, "rb").read() if os.path.exists(model_bin) else None
    orig_eval_bytes = open(eval_bin, "rb").read() if os.path.exists(eval_bin) else None
    orig_master_bytes = open(master_path, "rb").read() if os.path.exists(master_path) else None
    created_v3 = False

    def _row_count(path):
        if not os.path.exists(path):
            return 0
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return max(0, sum(1 for _ in f) - 1)

    if _row_count(master_path) < 20 and os.path.exists(master_path):
        os.remove(master_path)

    if _row_count(v3_path) < 20 and _row_count(master_path) < 20:
        os.makedirs(upload_dir, exist_ok=True)
        rows = ["price,bed_rooms,bath_rooms,carport,land_area,building_area,district,city,njop/m2"]
        sample_locs = [
            ("Tebet", "Jakarta Selatan", 12000000),
            ("Menteng", "Jakarta Pusat", 20000000),
            ("Kembangan", "Jakarta Barat", 9000000),
            ("Duren Sawit", "Jakarta Timur", 7500000),
            ("Kelapa Gading", "Jakarta Utara", 13000000),
        ]
        for i in range(30):
            dist, city, njop = sample_locs[i % len(sample_locs)]
            land = 80 + i * 10
            bldg = 70 + i * 8
            bed = 2 + (i % 4)
            bath = 1 + (i % 3)
            carport = i % 3
            price = int(land * njop + bldg * 5000000 + bed * 100000000)
            rows.append(f"{price},{bed},{bath},{carport},{land},{bldg},{dist},{city},{njop}")
        with open(v3_path, "w", encoding="utf-8") as f:
            f.write("\n".join(rows) + "\n")
        created_v3 = True

    yield

    if created_v3 and os.path.exists(v3_path):
        try:
            os.remove(v3_path)
        except OSError:
            pass
    if orig_master_bytes is not None:
        with open(master_path, "wb") as f:
            f.write(orig_master_bytes)
    elif os.path.exists(master_path):
        try:
            os.remove(master_path)
        except OSError:
            pass
    if orig_model_bytes is not None:
        with open(model_bin, "wb") as f:
            f.write(orig_model_bytes)
    if orig_eval_bytes is not None:
        with open(eval_bin, "wb") as f:
            f.write(orig_eval_bytes)


def test_admin_retrain_model_flow(client, app, ensure_retrain_dataset):
    """Memverifikasi pemicu pelatihan ulang model (retrain) dan switch model."""
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id) if orig_active else None

    # 1. Trigger retrain via JSON API
    response = client.post("/admin/retrain", json={"split_ratio": "80:20"})
    assert response.status_code == 201
    json_data = response.get_json()
    assert json_data["status"] == "success"
    assert "version" in json_data["data"]
    assert json_data["data"]["r2_score"] > 0
    new_model_id = json_data["data"]["model_id"]

    # 2. Switch model to the new model
    switch_res = client.post(f"/admin/switch-model/{new_model_id}", follow_redirects=True)
    assert switch_res.status_code == 200
    html = switch_res.get_data(as_text=True)
    assert "Model aktif berhasil dialihkan" in html

    # 3. Clean up the retrained model via delete-model endpoint
    with app.app_context():
        from app.models.ml import MLModel
        v1_model = MLModel.query.filter_by(version="v1.0.0").first()
        v1_id = str(v1_model.id)

    switch_back = client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)
    assert switch_back.status_code == 200
    assert "Model aktif berhasil dialihkan" in switch_back.get_data(as_text=True)

    del_res = client.post(f"/admin/delete-model/{new_model_id}", follow_redirects=True)
    assert del_res.status_code == 200
    assert "berhasil dihapus" in del_res.get_data(as_text=True)

    if orig_active_id and orig_active_id != v1_id:
        client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)


def test_admin_delete_model_flow(client, app, ensure_retrain_dataset):
    """Memverifikasi penghapusan model ML (Opsi B): proteksi model utama, proteksi model aktif, dan sukses hapus model standby."""
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id) if orig_active else None
        v1_model = MLModel.query.filter_by(version="v1.0.0").first()
        assert v1_model is not None
        v1_id = str(v1_model.id)

    # 1. Coba hapus model v1.0.0 (Harus ditolak karena model utama)
    res_del_v1 = client.post(f"/admin/delete-model/{v1_id}", follow_redirects=True)
    assert res_del_v1.status_code == 200
    html_v1 = res_del_v1.get_data(as_text=True)
    assert "Model utama (v1.0.0) tidak dapat dihapus" in html_v1

    # 2. Retrain model baru
    res_retrain = client.post("/admin/retrain", json={"split_ratio": "80:20"})
    assert res_retrain.status_code == 201
    retrain_data = res_retrain.get_json()
    new_model_id = retrain_data["data"]["model_id"]

    # 3. Switch ke model baru agar aktif
    client.post(f"/admin/switch-model/{new_model_id}", follow_redirects=True)

    # 4. Coba hapus model baru saat sedang aktif (Harus ditolak)
    res_del_active = client.post(f"/admin/delete-model/{new_model_id}", follow_redirects=True)
    assert res_del_active.status_code == 200
    html_active = res_del_active.get_data(as_text=True)
    assert "Model yang sedang aktif tidak dapat dihapus" in html_active

    # 5. Switch kembali ke v1.0.0
    client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)

    # 6. Hapus model baru saat berstatus standby (Harus sukses)
    res_del_success = client.post(f"/admin/delete-model/{new_model_id}", follow_redirects=True)
    assert res_del_success.status_code == 200
    html_success = res_del_success.get_data(as_text=True)
    assert "berhasil dihapus" in html_success

    # 7. Verifikasi di database model sudah hilang
    with app.app_context():
        from app.models.ml import MLModel
        from app.models.log import SystemAuditLog
        deleted = db.session.get(MLModel, uuid.UUID(new_model_id))
        assert deleted is None
        audit = SystemAuditLog.query.filter_by(action_type="MODEL_DELETE").first()
        assert audit is not None

    if orig_active_id and orig_active_id != v1_id:
        client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)


def test_admin_upload_switch_delete_location_sync(client, app, ensure_retrain_dataset):
    """
    Memverifikasi sinkronisasi lokasi & gabungan dataset antar model:
    - Upload dataset baru (Kabupaten Sidoarjo) saat v1.0.0 aktif:
      1. MasterLocation milik v1.0.0 TIDAK tertimpa oleh dataset baru sebelum model baru diaktifkan.
      2. Model baru dilatih dari gabungan dataset v1.0.0 + dataset baru.
      3. Switch ke model baru -> Kabupaten Sidoarjo + lokasi v1.0.0 muncul di MasterLocation.
      4. Switch kembali ke v1.0.0 & hapus model baru -> Kabupaten Sidoarjo terhapus dari MasterLocation.
    """
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id) if orig_active else None
        v1_model = MLModel.query.filter_by(version="v1.0.0").first()
        assert v1_model is not None
        v1_id = str(v1_model.id)
        existing_ids = {m.id for m in MLModel.query.all()}

    client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)

    csv_content = (
        b"price,bed,bath,carport,surface_area,building_area,district,city\n"
        b"850000000,3,2,1,90,70,Sidoarjo,Kabupaten Sidoarjo\n"
        b"950000000,3,2,1,105,85,Waru,Kabupaten Sidoarjo\n"
    )
    unique_filename = f"sidoarjo_sync_{uuid.uuid4().hex[:6]}.csv"
    res_upload = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(csv_content), unique_filename),
            "split_ratio": "80:20",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res_upload.status_code == 200
    assert "berhasil diunggah" in res_upload.get_data(as_text=True)

    with app.app_context():
        from app.models.ml import MLModel
        # Saat v1.0.0 masih aktif, Kabupaten Sidoarjo belum boleh menimpa lokasi v1.0.0
        assert MasterLocation.query.filter_by(city="Kabupaten Sidoarjo").first() is None

        new_models = [m for m in MLModel.query.all() if m.id not in existing_ids]
        assert len(new_models) == 1
        new_model = new_models[0]
        new_model_id = str(new_model.id)

    # Switch ke model baru -> lokasi gabungan (Jakarta + Kabupaten Sidoarjo) aktif
    res_switch = client.post(f"/admin/switch-model/{new_model_id}", follow_redirects=True)
    assert res_switch.status_code == 200
    assert "Model aktif berhasil dialihkan" in res_switch.get_data(as_text=True)

    with app.app_context():
        assert MasterLocation.query.filter_by(city="Kabupaten Sidoarjo", district="Sidoarjo").first() is not None
        assert MasterLocation.query.filter_by(city="Kabupaten Sidoarjo", district="Waru").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is not None

    # Switch kembali ke v1.0.0 -> Kabupaten Sidoarjo hilang dari MasterLocation
    client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)
    with app.app_context():
        assert MasterLocation.query.filter_by(city="Kabupaten Sidoarjo").first() is None

    # Delete model baru -> bersih total
    res_del = client.post(f"/admin/delete-model/{new_model_id}", follow_redirects=True)
    assert res_del.status_code == 200
    assert "berhasil dihapus" in res_del.get_data(as_text=True)

    with app.app_context():
        assert MasterLocation.query.filter_by(city="Kabupaten Sidoarjo").first() is None
        leftover_meta = DatasetMetadata.query.filter_by(file_name=unique_filename).first()
        if leftover_meta:
            db.session.delete(leftover_meta)
            db.session.commit()
        leftover_path = os.path.join(app.root_path, "..", "uploads", "datasets", unique_filename)
        if os.path.exists(leftover_path):
            os.remove(leftover_path)

    if orig_active_id and orig_active_id != v1_id:
        client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)


def test_admin_chained_upload_combines_active_model_dataset(client, app, ensure_retrain_dataset):
    """
    Memverifikasi alur berantai:
    - Saat v1.0.0 aktif, upload dataset Jogja -> model baru M1 dilatih dari (dataset v1.0.0 + Jogja),
      Dataset_File menunjuk ke master M1 (bukan Jogja saja), dan saat diaktifkan memuat Jakarta + Jogja.
    - Saat M1 aktif, upload dataset Bandung -> model baru M2 dilatih dari (dataset M1 + Bandung),
      sehingga memuat Jakarta + Jogja + Bandung.
    """
    import joblib
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id)
        v1_model = MLModel.query.filter_by(version="v1.0.0").first()
        assert v1_model is not None
        v1_id = str(v1_model.id)
        existing_ids = {m.id for m in MLModel.query.all()}

    client.post(f"/admin/switch-model/{v1_id}", follow_redirects=True)

    jogja_csv = (
        b"price,bed,bath,carport,surface_area,building_area,district,city,njop/m2\n"
        b"1200000000,3,2,1,110,90,Depok,Sleman,4500000\n"
        b"1500000000,4,3,1,130,110,Gondokusuman,Kota Yogyakarta,6000000\n"
    )
    jogja_file = f"jogja_chain_{uuid.uuid4().hex[:6]}.csv"
    res1 = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(jogja_csv), jogja_file),
            "split_ratio": "80:20",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res1.status_code == 200
    html1 = res1.get_data(as_text=True)
    assert "digabungkan dengan dataset lama" in html1

    with app.app_context():
        from app.models.ml import MLModel
        m1_list = [m for m in MLModel.query.all() if m.id not in existing_ids]
        assert len(m1_list) == 1
        m1 = m1_list[0]
        m1_id = str(m1.id)
        m1_slug = m1.version.replace(".", "_")
        ev1 = joblib.load(os.path.join(app.root_path, "..", "models_artefacts", f"hasil_xgb_{m1_slug}.pkl"))
        jogja_stem = os.path.splitext(jogja_file)[0]
        assert ev1["Dataset_File"] == f"jakarta_house_v3+{jogja_stem}.csv"
        assert not os.path.exists(os.path.join(app.root_path, "..", "uploads", "datasets", jogja_file))
        assert DatasetMetadata.query.filter_by(file_name=jogja_file).first() is None
        assert ev1["counts"]["added_count"] == 2
        assert ev1["counts"]["total_count"] == ev1["counts"]["base_count"] + 2
        assert ev1["Raw_Dataset_Rows"] == ev1["counts"]["raw_base_count"] + 2
        m1_total = ev1["counts"]["total_count"]
        m1_raw_total = ev1["Raw_Dataset_Rows"]

    # Aktifkan M1 -> harus berisi Jakarta + Sleman + Kota Yogyakarta
    client.post(f"/admin/switch-model/{m1_id}", follow_redirects=True)
    with app.app_context():
        assert MasterLocation.query.filter_by(city="Sleman", district="Depok").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is not None

    # Upload Bandung saat M1 aktif -> harus digabung dengan dataset M1 (Jakarta + Jogja + Bandung)
    bandung_csv = (
        b"price,bed,bath,carport,surface_area,building_area,district,city,njop/m2\n"
        b"1800000000,3,2,1,120,100,Coblong,Kota Bandung,7000000\n"
    )
    bandung_file = f"bandung_chain_{uuid.uuid4().hex[:6]}.csv"
    res2 = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(bandung_csv), bandung_file),
            "split_ratio": "80:20",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res2.status_code == 200
    assert "digabungkan dengan dataset lama" in res2.get_data(as_text=True)

    with app.app_context():
        from app.models.ml import MLModel
        m2_list = [m for m in MLModel.query.all() if m.id not in existing_ids and str(m.id) != m1_id]
        assert len(m2_list) == 1
        m2 = m2_list[0]
        m2_id = str(m2.id)
        m2_slug = m2.version.replace(".", "_")
        ev2 = joblib.load(os.path.join(app.root_path, "..", "models_artefacts", f"hasil_xgb_{m2_slug}.pkl"))
        bandung_stem = os.path.splitext(bandung_file)[0]
        assert ev2["Dataset_File"] == f"jakarta_house_v3+{jogja_stem}+{bandung_stem}.csv"
        assert not os.path.exists(os.path.join(app.root_path, "..", "uploads", "datasets", bandung_file))
        assert DatasetMetadata.query.filter_by(file_name=bandung_file).first() is None
        assert ev2["counts"]["base_count"] == m1_total
        assert ev2["counts"]["added_count"] == 1
        assert ev2["counts"]["total_count"] == m1_total + 1
        assert ev2["Raw_Dataset_Rows"] == m1_raw_total + 1

    # Aktifkan M2 -> harus berisi Jakarta + Sleman + Kota Bandung
    client.post(f"/admin/switch-model/{m2_id}", follow_redirects=True)
    with app.app_context():
        assert MasterLocation.query.filter_by(city="Kota Bandung", district="Coblong").first() is not None
        assert MasterLocation.query.filter_by(city="Sleman", district="Depok").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is not None

    # Bersihkan M2 & M1 dan kembalikan ke model aktif semula
    client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)
    client.post(f"/admin/delete-model/{m2_id}", follow_redirects=True)
    client.post(f"/admin/delete-model/{m1_id}", follow_redirects=True)

    with app.app_context():
        for fn in (jogja_file, bandung_file):
            meta = DatasetMetadata.query.filter_by(file_name=fn).first()
            if meta:
                db.session.delete(meta)
            fp = os.path.join(app.root_path, "..", "uploads", "datasets", fn)
            if os.path.exists(fp):
                os.remove(fp)
        db.session.commit()


def test_admin_upload_without_combining_old_dataset(client, app, ensure_retrain_dataset):
    """
    Memverifikasi opsi checkbox 'Gabungkan dengan data lama' saat TIDAK dicentang:
    - Model baru hanya dilatih dari dataset baru (base_count == 0)
    - Berkas baru tidak dihapus dan menjadi Dataset_File milik model baru
    - Saat model baru diaktifkan, MasterLocation hanya berisi lokasi dari dataset baru tersebut
    """
    import joblib
    login_admin(client)

    dash_html = client.get("/admin/dashboard").get_data(as_text=True)
    assert 'name="combine_existing"' in dash_html
    assert "Gabungkan dengan data lama" in dash_html

    with app.app_context():
        from app.models.ml import MLModel
        orig_active = MLModel.query.filter_by(is_active=True).first()
        orig_active_id = str(orig_active.id) if orig_active else None
        existing_ids = {m.id for m in MLModel.query.all()}

    rows = ["price,bed_rooms,bath_rooms,carport,land_area,building_area,district,city,njop/m2"]
    for i in range(25):
        dist = "Depok" if i % 2 == 0 else "Gondokusuman"
        city = "Sleman" if i % 2 == 0 else "Kota Yogyakarta"
        rows.append(f"{1200000000 + i * 25000000},3,2,1,{100 + i * 2},{80 + i * 2},{dist},{city},5000000")
    csv_bytes = ("\n".join(rows) + "\n").encode("utf-8")
    only_new_file = f"only_new_{uuid.uuid4().hex[:6]}.csv"

    res = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(csv_bytes), only_new_file),
            "split_ratio": "80:20",
            "combine_mode_submitted": "1",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert "berhasil diunggah" in res.get_data(as_text=True)

    with app.app_context():
        from app.models.ml import MLModel
        new_models = [m for m in MLModel.query.all() if m.id not in existing_ids]
        assert len(new_models) == 1
        m_new = new_models[0]
        m_new_id = str(m_new.id)
        m_slug = m_new.version.replace(".", "_")

        ev = joblib.load(os.path.join(app.root_path, "..", "models_artefacts", f"hasil_xgb_{m_slug}.pkl"))
        assert ev["Dataset_File"] == only_new_file
        assert ev["Total_Dataset_Rows"] == 25
        assert ev["Raw_Dataset_Rows"] == 25
        assert ev["counts"]["base_count"] == 0
        assert os.path.exists(os.path.join(app.root_path, "..", "uploads", "datasets", only_new_file))
        assert DatasetMetadata.query.filter_by(file_name=only_new_file).first() is not None

    # Aktifkan model baru -> MasterLocation hanya berisi Sleman & Kota Yogyakarta (tanpa Jakarta)
    client.post(f"/admin/switch-model/{m_new_id}", follow_redirects=True)
    with app.app_context():
        assert MasterLocation.query.filter_by(city="Sleman", district="Depok").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is None

    # Kembalikan ke model aktif semula & hapus model baru beserta berkasnya
    if orig_active_id:
        client.post(f"/admin/switch-model/{orig_active_id}", follow_redirects=True)
    client.post(f"/admin/delete-model/{m_new_id}", follow_redirects=True)
    with app.app_context():
        assert DatasetMetadata.query.filter_by(file_name=only_new_file).first() is None
        assert not os.path.exists(os.path.join(app.root_path, "..", "uploads", "datasets", only_new_file))


def test_duplicate_upload_and_delete_leaves_no_orphan_dataset_metadata(client, app, ensure_retrain_dataset):
    """
    Memverifikasi unggah nama berkas yang sama berkali-kali (baik mode terpisah maupun gabung)
    lalu menghapus seluruh model turunannya tidak menyisakan metadata yatim di Dataset Manager.
    """
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        existing_ids = {m.id for m in MLModel.query.all()}
        upload_dir = os.path.normpath(os.path.join(app.root_path, "..", "uploads", "datasets"))
        initial_csvs = {f for f in os.listdir(upload_dir) if f.endswith(".csv")}

    rows = ["price,bed_rooms,bath_rooms,carport,land_area,building_area,district,city,njop/m2"]
    for i in range(25):
        rows.append(f"{1100000000 + i * 20000000},3,2,1,{95 + i * 2},{75 + i * 2},Depok,Sleman,5000000")
    csv_bytes = ("\n".join(rows) + "\n").encode("utf-8")
    shared_name = f"dup_sync_{uuid.uuid4().hex[:6]}.csv"

    # 1. Unggah pertama (mode data baru saja -> file shared_name disimpan dan dipakai model 1)
    res1 = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(csv_bytes), shared_name),
            "split_ratio": "80:20",
            "combine_mode_submitted": "1",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res1.status_code == 200

    # 2. Unggah kedua dengan nama berkas yang sama (mode gabung dengan data lama -> model 2)
    res2 = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(csv_bytes), shared_name),
            "split_ratio": "80:20",
            "combine_mode_submitted": "1",
            "combine_existing": "1",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res2.status_code == 200

    with app.app_context():
        from app.models.ml import MLModel
        # Metadata untuk shared_name harus unik (upsert, tidak boleh dobel) dan berkas masih terjaga karena dipakai model 1
        assert DatasetMetadata.query.filter_by(file_name=shared_name).count() == 1
        assert os.path.exists(os.path.join(upload_dir, shared_name))
        created_models = [m for m in MLModel.query.all() if m.id not in existing_ids]
        assert len(created_models) == 2
        created_ids = [str(m.id) for m in created_models]

    # 3. Hapus kedua model baru
    for mid in created_ids:
        del_res = client.post(f"/admin/delete-model/{mid}", follow_redirects=True)
        assert del_res.status_code == 200

    # 4. Pastikan berkas, metadata DB, dan hitungan Dataset Manager (N) di dashboard bersih kembali
    dash_res = client.get("/admin/dashboard")
    assert dash_res.status_code == 200
    dash_html = dash_res.get_data(as_text=True)

    with app.app_context():
        final_csvs = {f for f in os.listdir(upload_dir) if f.endswith(".csv")}
        assert final_csvs == initial_csvs
        assert DatasetMetadata.query.filter_by(file_name=shared_name).count() == 0
        assert not os.path.exists(os.path.join(upload_dir, shared_name))
        assert f"Dataset Manager ({len(final_csvs)})" in dash_html


def test_models_sorted_by_semantic_version():
    """Memverifikasi pengurutan daftar model mengikuti versi numerik semantik (v1.0.0 .. v1.10.0)."""
    from types import SimpleNamespace
    from app.blueprints.admin.routes import _version_sort_key

    sample = [
        SimpleNamespace(version="v1.10.0"),
        SimpleNamespace(version="v1.2.0"),
        SimpleNamespace(version="v1.0.0"),
        SimpleNamespace(version="v1.3.0"),
        SimpleNamespace(version="v1.1.0"),
    ]
    ordered = [m.version for m in sorted(sample, key=_version_sort_key)]
    assert ordered == ["v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0", "v1.10.0"]


def test_upload_rejects_under_20_rows_without_saving_file(client, app):
    """Memverifikasi CSV < 20 baris pada mode data baru saja ditolak dan tidak masuk folder uploads/datasets."""
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
        existing_models = MLModel.query.count()
        existing_audits = SystemAuditLog.query.count()
        upload_dir = os.path.normpath(os.path.join(app.root_path, "..", "uploads", "datasets"))
        before_files = set(os.listdir(upload_dir))

    rows = ["price,bed_rooms,bath_rooms,carport,land_area,building_area,district,city,njop/m2"]
    for i in range(10):
        rows.append(f"{1000000000 + i * 10000000},3,2,1,{90 + i},{70 + i},Depok,Sleman,5000000")
    csv_bytes = ("\n".join(rows) + "\n").encode("utf-8")
    small_name = f"too_small_{uuid.uuid4().hex[:6]}.csv"

    res = client.post(
        "/admin/dataset/upload",
        data={
            "dataset_file": (io.BytesIO(csv_bytes), small_name),
            "split_ratio": "80:20",
            "combine_mode_submitted": "1",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert res.status_code == 200
    html = res.get_data(as_text=True)
    assert "minimal 20 baris" in html

    with app.app_context():
        from app.models.ml import MLModel
        assert not os.path.exists(os.path.join(upload_dir, small_name))
        assert set(os.listdir(upload_dir)) == before_files
        assert DatasetMetadata.query.filter_by(file_name=small_name).first() is None
        assert MLModel.query.count() == existing_models
        assert SystemAuditLog.query.count() == existing_audits


def test_training_preprocessing_matches_notebook_rules():
    """Memverifikasi normalisasi wilayah (Setiabudi->Setia Budi, strip) serta imputasi median sebelum deduplikasi."""
    import pandas as pd
    from app.services.training_service import TrainingService

    raw_df = pd.DataFrame([
        {
            "price": 3000000000,
            "bed": 3,
            "bath": 2,
            "carport": 1,
            "surface_area": 100.0,
            "building_area": 120.0,
            "district": " Setiabudi ",
            "city": " Jakarta Selatan ",
        },
        {
            "price": 3000000000,
            "bed": 3,
            "bath": 2,
            "carport": 1,
            "surface_area": None,
            "building_area": 120.0,
            "district": "Setia Budi",
            "city": "Jakarta Selatan",
        },
        {
            "price": 5000000000,
            "bed": 4,
            "bath": 3,
            "carport": 2,
            "surface_area": 100.0,
            "building_area": 150.0,
            "district": "Tebet",
            "city": "Jakarta Selatan",
        },
    ])

    cleaned = TrainingService._prepare_and_impute_df(raw_df, deduplicate=True)
    # Baris ke-2 memiliki surface_area=NaN yang diisi median (100.0) & Setiabudi->Setia Budi sehingga terdeduplikasi
    assert len(cleaned) == 2
    assert list(cleaned["district"]) == ["Setia Budi", "Tebet"]
    assert list(cleaned["city"]) == ["Jakarta Selatan", "Jakarta Selatan"]


def test_admin_csrf_protection_and_post_only_logout(client, app):
    """Memverifikasi proteksi CSRF form admin & logout hanya menerima metode POST."""
    login_admin(client)

    # Logout GET harus ditolak (405)
    get_logout = client.get("/admin/logout")
    assert get_logout.status_code == 405

    # Aktifkan CSRF sementara seperti mode produksi
    prev_csrf = app.config.get("WTF_CSRF_ENABLED")
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        dash_res = client.get("/admin/dashboard")
        assert dash_res.status_code == 200
        html = dash_res.get_data(as_text=True)

        # POST tanpa CSRF token harus ditolak 403
        no_csrf = client.post("/admin/quick-predict", data={
            "city": "Jakarta Selatan",
            "district": "Tebet",
            "surface_area": "100",
            "building_area": "120",
            "bed": "3",
            "bath": "2",
            "carport": "1",
        })
        assert no_csrf.status_code == 403

        # Ekstrak token CSRF dari halaman dashboard dan kirim POST valid
        import re as _re
        m = _re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
        assert m is not None
        token = m.group(1)
        ok_logout = client.post("/admin/logout", data={"csrf_token": token}, follow_redirects=False)
        assert ok_logout.status_code == 302
    finally:
        if prev_csrf is None:
            app.config.pop("WTF_CSRF_ENABLED", None)
        else:
            app.config["WTF_CSRF_ENABLED"] = prev_csrf


def test_split_ratio_and_small_dataset_adj_r2_guards(app, ensure_retrain_dataset):
    """Memverifikasi _parse_split_ratio aman dari rasio ekstrem & Adjusted R2 aman dari pembagian nol."""
    from app.services.training_service import TrainingService
    from app.models.ml import MLModel

    assert TrainingService._parse_split_ratio("0:10") == 0.20
    assert TrainingService._parse_split_ratio("10:0") == 0.20
    assert TrainingService._parse_split_ratio("-5:20") == 0.20
    assert TrainingService._parse_split_ratio("80:20") == 0.20

    # Buat CSV 25 baris dengan 15 kecamatan berbeda (n_test=5 < jumlah fitur encoded) -> tidak boleh ZeroDivisionError
    import tempfile
    rows = ["price,bed_rooms,bath_rooms,carport,land_area,building_area,district,city,njop/m2"]
    for i in range(25):
        dist = f"Kec_{i % 15}"
        rows.append(f"{1500000000 + i * 50000000},3,2,1,{100 + i * 3},{80 + i * 2},{dist},Sleman,5000000")

    with app.app_context():
        existing_ids = {m.id for m in MLModel.query.all()}
        with tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False, encoding="utf-8") as tmp:
            tmp.write("\n".join(rows) + "\n")
            tmp_path = tmp.name

        created_id = None
        try:
            new_model, eval_data = TrainingService.train_model(
                dataset_path=tmp_path,
                split_ratio="80:20",
                activate_immediately=False,
                combine_with_base=False,
            )
            created_id = str(new_model.id)
            assert new_model.id not in existing_ids
            assert "Adjusted R2" in eval_data["Testing"]
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            if created_id:
                login_admin(app.test_client())
                c = app.test_client()
                c.post("/admin/login", data={"identity": "admin_hanif", "password": TEST_ADMIN_PASSWORD})
                c.post(f"/admin/delete-model/{created_id}")


def test_admin_broadcast_notification(client, app):
    """Memverifikasi broadcast notifikasi in-app dari Web Admin ke pengguna mobile aktif (BE-03)."""
    from app.models.notification import Notification
    from app.models.user import User

    unique_email = f"broadcast_{uuid.uuid4().hex[:8]}@test.com"
    reg_res = client.post("/api/v1/auth/register", json={
        "full_name": "Broadcast Target User",
        "email": unique_email,
        "password": "Password123!",
        "confirm_password": "Password123!",
    })
    assert reg_res.status_code == 201
    target_user_id = uuid.UUID(reg_res.get_json()["data"]["id"])

    login_admin(client)

    # 1. Validasi payload tidak valid -> 400
    bad_res = client.post("/admin/notifications/broadcast", json={
        "title": "Hi",
        "message": "Pendek",
        "notif_type": "UNKNOWN_TYPE",
    })
    assert bad_res.status_code == 400
    assert bad_res.get_json()["error_code"] == "INVALID_INPUT_SCHEMA"

    # 2. Kirim broadcast valid -> 201
    broadcast_title = f"Pembaruan Harga {uuid.uuid4().hex[:6]}"
    ok_res = client.post("/admin/notifications/broadcast", json={
        "title": broadcast_title,
        "message": "Indeks harga properti kuartal terbaru sudah tersedia untuk simulasi.",
        "notif_type": "MARKET_UPDATE",
    })
    assert ok_res.status_code == 201
    res_json = ok_res.get_json()
    assert res_json["status"] == "success"
    assert res_json["data"]["recipients_count"] >= 1
    assert res_json["data"]["type"] == "MARKET_UPDATE"

    with app.app_context():
        user_notif = Notification.query.filter_by(
            user_id=target_user_id,
            title=broadcast_title,
        ).first()
        assert user_notif is not None
        assert user_notif.type == "MARKET_UPDATE"

        audit = SystemAuditLog.query.filter_by(action_type="NOTIFICATION_BROADCAST").order_by(
            SystemAuditLog.created_at.desc()
        ).first()
        assert audit is not None
        assert broadcast_title in audit.description

        # Bersihkan user uji
        target_user = db.session.get(User, target_user_id)
        if target_user:
            db.session.delete(target_user)
            db.session.commit()









