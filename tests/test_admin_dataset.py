import os
import io
import uuid
import pytest
from app.extensions import db
from app.models.ml import DatasetMetadata
from app.models.location import MasterLocation, MarketStatistic
from app.models.log import SystemAuditLog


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

def login_admin(client, identity="admin_hanif", password="Admin123!"):
    """Helper untuk mengautentikasi sesi administrator."""
    return client.post("/admin/login", data={
        "identity": identity,
        "password": password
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


def test_admin_upload_dataset_success(client, app):
    """
    Memverifikasi unggah berkas CSV baru:
    - File tersimpan di uploads/datasets
    - Metadata tercatat di dataset_metadata
    - MasterLocation & MarketStatistic tersinkronisasi dari CSV
    - Audit log tercatat di system_audit_logs
    """
    login_admin(client)

    with app.app_context():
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

    # Verifikasi record di database
    with app.app_context():
        record = DatasetMetadata.query.filter_by(file_name=unique_filename).first()
        assert record is not None
        assert record.total_records == 3
        assert record.file_size_bytes == len(csv_content)
        assert record.file_path == f"uploads/datasets/{unique_filename}"

        assert MasterLocation.query.filter_by(city="Jakarta Pusat", district="Menteng").first() is not None
        assert MasterLocation.query.filter_by(city="Jakarta Barat", district="Kebon Jeruk").first() is not None
        assert MarketStatistic.query.filter_by(city="Jakarta Pusat", district=None).first() is not None

        audit = SystemAuditLog.query.filter_by(action_type="DATASET_UPLOAD").order_by(SystemAuditLog.created_at.desc()).first()
        assert audit is not None
        assert unique_filename in audit.description

        # Cleanup berkas sementara dan record uji coba agar basis data & direktori tetap bersih
        uploaded_path = os.path.join(app.root_path, "..", "uploads", "datasets", unique_filename)
        if os.path.exists(uploaded_path):
            try:
                os.remove(uploaded_path)
            except OSError:
                pass
        db.session.delete(record)
        db.session.delete(audit)
        db.session.commit()
        _restore_market_tables(saved_locs, saved_stats)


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


def test_admin_delete_model_flow(client, app, ensure_retrain_dataset):
    """Memverifikasi penghapusan model ML (Opsi B): proteksi model utama, proteksi model aktif, dan sukses hapus model standby."""
    login_admin(client)

    with app.app_context():
        from app.models.ml import MLModel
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


