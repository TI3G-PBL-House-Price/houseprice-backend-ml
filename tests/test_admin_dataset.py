import os
import io
import uuid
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


def test_admin_retrain_model_flow(client, app):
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


def test_admin_delete_model_flow(client, app):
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


