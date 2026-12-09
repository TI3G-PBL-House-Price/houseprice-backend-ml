# 🏠 HousePrice Backend & Machine Learning Service

[![Python](https://img.shields.io/badge/Python-3.13-3776AB?style=flat&logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.1.3-000000?style=flat&logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-15_Alpine-336791?style=flat&logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![XGBoost](https://img.shields.io/badge/XGBoost-2.0%2B_%2B_NJOP-2072AF?style=flat&logo=xgboost&logoColor=white)](https://xgboost.readthedocs.io/)
[![Firebase](https://img.shields.io/badge/FCM-Firebase_Admin-FFCA28?style=flat&logo=firebase&logoColor=black)](https://firebase.google.com/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=flat&logo=docker&logoColor=white)](https://www.docker.com/)
[![Tests](https://img.shields.io/badge/Pytest-53_Passed-success?style=flat&logo=pytest&logoColor=white)](https://docs.pytest.org/)

Repositori ini memuat implementasi backend RESTful API, orkestrasi basis data PostgreSQL relasional (9 tabel), runtime inferensi *Machine Learning* regresi harga properti DKI Jakarta, layanan notifikasi *in-app* & push notification **Firebase Cloud Messaging (FCM)**, serta antarmuka **Web Admin Console** untuk ekosistem **HousePrice** (*Product-Based Learning* Semester 5 TI-3G, Politeknik Negeri Malang).

> 🌐 **Production Server:** `https://api.houseprice.me` • **Admin Console:** `https://api.houseprice.me/admin/dashboard`

---

## 📌 Daftar Isi
1. [Fitur Utama & Arsitektur](#-fitur-utama--arsitektur)
2. [Prasyarat Sistem (Prerequisites)](#-prasyarat-sistem-prerequisites)
3. [Cara Cepat Menjalankan Proyek (Quick Start)](#-cara-cepat-menjalankan-proyek-quick-start)
4. [Panduan Instalasi Awal (Setup dari Nol)](#-panduan-instalasi-awal-setup-dari-nol)
5. [Menjalankan via Docker Compose](#-menjalankan-via-docker-compose)
6. [Konfigurasi Kredensial Seeder & Rotasi Password](#-konfigurasi-kredensial-seeder--rotasi-password)
7. [Daftar Endpoint RESTful API & Web Admin](#-daftar-endpoint-restful-api--web-admin)
8. [Otomasi Pengujian Mutu (Pytest & CI)](#-otomasi-pengujian-mutu-pytest--ci)
9. [Handover Integrasi Model ML (.pkl)](#-handover-integrasi-model-ml-pkl)
10. [Struktur Direktori Proyek](#-struktur-direktori-proyek)
11. [Tim Pengembang](#-tim-pengembang)

---

## 🚀 Fitur Utama & Arsitektur

* **Flask Application Factory Pattern:** Modularitas kode berbasis `create_app()` pada `app/__init__.py` dengan pemisahan dependensi pada `app/extensions.py` dan perlindungan `ProxyFix` untuk reverse proxy Coolify/Traefik.
* **Strict Gate JWT Authentication & Security Hardening:**
  - Enkripsi kata sandi **Bcrypt** (*cost factor* `rounds=12`) dan validasi panjang/tipe kata sandi (`<= 72` karakter).
  - Token JWT HS256 dengan claim `jti` dan `token_version` (`users.token_version`) sehingga aksi *logout* (`POST /api/v1/auth/logout`) maupun ganti kata sandi mencabut seluruh sesi lama secara lintas-worker (`401 TOKEN_REVOKED`).
  - Penjagaan rute menggunakan decorator `@token_required`, *rate limiting* berbasis memori (`app/middlewares/rate_limit.py`), batas payload `MAX_CONTENT_LENGTH` (16 MB / HTTP `413`), security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`), dan validasi *fail-fast* secret produksi di `app/config.py`.
* **Skema 9 Tabel Relasional PostgreSQL:**
  - Model relasional lengkap dengan native UUID, *foreign key constraints*, *composite indexes*, `njop_per_m2` pada `master_locations`, constraint unik versi `ml_models`, serta *partial unique index* `idx_ml_models_active`.
  - Manajemen migrasi DDL otomatis menggunakan **Alembic** (`flask db upgrade`).
* **ML Service Layer & TrainingService (XGBoost + NJOP):**
  - Pemuatan artefak biner pipeline Scikit-Learn + XGBoost (`models_artefacts/house_price_xgb_model.pkl`) dengan *in-memory caching*, pemantauan `_model_mtime` multi-worker, dan *graceful fallback* berbasis statistik harga pasar per $m^2$.
  - Kalkulasi rentang toleransi wajar ($\pm 10\%$) dan pencatatan latensi komputasi server ($< 1.500$ ms) ke `prediction_logs`.
  - Pelatihan ulang model nyata via `TrainingService` (`app/services/training_service.py`) beserta artefak berversi (`house_price_xgb_v*.pkl` & `hasil_xgb_v*.pkl`).
* **Notifikasi In-App & Firebase Push Notifications (`FcmPushService`):**
  - Pemicu notifikasi otomatis saat registrasi akun baru, prediksi pertama pengguna, unggah dataset, retraining, dan pergantian model aktif.
  - Pengiriman push notification Android FCM HTTP v1 (*high-importance channel* `houseprice_high_importance`, multicast batch maks. 500 token, dan pembersihan otomatis token usang `UnregisteredError`) melalui `app/services/fcm_service.py`.
* **Web Admin Console (`/admin`):**
  - Antarmuka 1 halaman *Glassmorphism & Dot-Matrix UI* responsif menggunakan **Tailwind CSS** + **Chart.js** dengan tipografi *Inter* & *JetBrains Mono*, logo resmi **Roofline Analytics** (`app/static/favicon.svg`), toggle **Light / Dark Mode** persisten (`localStorage`), dan halaman login *Split Glass Portal* (`login.html`).
  - 4 kartu KPI dengan micro-visual (SVG radial ring $R^2$, Error Validasi MAE/RMSE, sparkline Latensi API, dan progres rasio dataset bersih).
  - Grafik **Statistik Pasar per Wilayah** (horizontal bar terurut dengan toggle `Rp / m²` vs `Jumlah Unit`) dan switcher grafik telemetri (**Tren Latensi API** | **Distribusi Kueri Wilayah** terfilter kota aktif | **Benchmark Model Registry**).
  - *Live Inference Workbench* dengan **Searchable Dropdown Kecamatan** (tersinkron dinamis dari `master_locations`), stempel waktu otomatis **WIB (UTC+7)**, manajemen unggah dataset CSV (staging minimal 20 baris, opsi gabung data lama `<awal>+<baru>.csv`, pratinjau 10 baris), manajemen switch/hapus model non-utama, konsol **Broadcast Notifikasi In-App + FCM**, serta proteksi **CSRF sesi** + audit log (`system_audit_logs`).
* **Observabilitas & Bebas Data Dummy:**
  - Rute `/health` memverifikasi *heartbeat query* koneksi PostgreSQL (`SELECT 1`).
  - Seluruh data referensi aktif (42 kecamatan di 5 kota administrasi DKI Jakarta, 47 entitas statistik pasar, metadata dataset, dan model ML) bersumber langsung dari dataset aktif (`jakarta_house_v3.csv`) dan artefak `.pkl`.

---

## 💻 Prasyarat Sistem (Prerequisites)

Sebelum menjalankan proyek, pastikan perangkat Anda telah terpasang:
* **Python 3.11 s.d. 3.13** (Dianjurkan Python 3.13)
* **PostgreSQL 15+** atau **Docker Desktop** (untuk menjalankan container database)
* **Git** (CLI version control)

---

## ⚡ Cara Cepat Menjalankan Proyek (Quick Start)

Gunakan 4 langkah praktis ini untuk menjalankan server sehari-hari jika Anda sudah pernah menyelesaikan instalasi awal:

```powershell
# 1. Pastikan aplikasi Docker Desktop sudah dibuka di Windows (Engine running)

# 2. Nyalakan kontainer database PostgreSQL di background
docker-compose up -d db

# 3. Aktifkan virtual environment Python
.\venv\Scripts\Activate.ps1
# (Atau: .\.venv\Scripts\Activate.ps1 jika folder venv Anda bernama .venv)

# 4. Jalankan server backend Flask
python run.py
```

Setelah server aktif di `http://127.0.0.1:5000`:
* 🌐 **Web Admin Console:** Akses [http://localhost:5000/admin/login](http://localhost:5000/admin/login) (gunakan akun admin dan `SEED_ADMIN_PASSWORD` dari `.env`).
* 🩺 **Health Check API:** Akses [http://localhost:5000/health](http://localhost:5000/health) untuk memverifikasi kesiapan server dan database.

> [!NOTE]
> Jika database baru saja dibuat atau datanya kosong, jalankan migrasi dan seeder terlebih dahulu sebelum `python run.py`:
> ```powershell
> flask db upgrade
> python seed.py
> ```

---

## 🛠 Panduan Instalasi Awal (Setup dari Nol)

### Langkah 1: Kloning Repositori
Kloning repositori ini beserta submodule dokumentasinya:
```powershell
git clone --recurse-submodules https://github.com/TI3G-PBL-House-Price/houseprice-backend-ml.git
cd houseprice-backend-ml
```

### Langkah 2: Buat & Aktifkan Virtual Environment
* **Windows (PowerShell):**
  ```powershell
  python -m venv venv
  .\venv\Scripts\Activate.ps1
  ```
* **Linux / macOS (Bash):**
  ```bash
  python3 -m venv venv
  source venv/bin/activate
  ```

### Langkah 3: Instalasi Dependensi
Pasang seluruh paket pustaka Python yang dibutuhkan:
```powershell
pip install --upgrade pip
pip install -r requirements.txt
```

### Langkah 4: Konfigurasi File Environment (`.env`)
Salin file konfigurasi contoh `.env.example` menjadi `.env`:
```powershell
cp .env.example .env
```
Sesuaikan parameter koneksi basis data, keamanan, dan opsional Firebase pada `.env`:
```ini
FLASK_ENV=development
FLASK_APP=run.py
SECRET_KEY=kunci-rahasia-sesi-admin-minimal-32-karakter-acak
JWT_SECRET_KEY=kunci-jwt-hs256-panjang-dan-sangat-rahasia-minimal-32
JWT_ACCESS_TOKEN_EXPIRES_DAYS=7

DB_HOST=localhost
DB_PORT=5432
DB_NAME=houseprice_db
DB_USER=houseprice_admin
DB_PASSWORD=houseprice_secret_pass

SEED_ADMIN_PASSWORD=ganti-password-admin-kuat-minimal-12-karakter
SEED_DEMO_USERS=true
SEED_USER_PASSWORD=ganti-password-user-demo-lokal

MODEL_PATH=models_artefacts/house_price_xgb_model.pkl
ALLOWED_ORIGINS=http://localhost:3000,http://127.0.0.1:3000

FCM_ENABLED=true
FIREBASE_CREDENTIALS_PATH=instance/firebase-service-account.json
# Untuk Coolify / PaaS, tempel raw JSON atau Base64 JSON pada variabel berikut:
# FIREBASE_CREDENTIALS_JSON=
```

### Langkah 5: Jalankan Basis Data PostgreSQL
Jika menggunakan Docker, jalankan container PostgreSQL secara instan:
```powershell
docker-compose up -d db
```
*(Atau pastikan service PostgreSQL lokal Anda aktif dengan kredensial yang sesuai di `.env`)*.

> [!TIP]
> **Menangani Bentrok Port 5432 (Jika Laptop Memiliki PostgreSQL Lokal):**
> Jika di laptop Anda sudah terpasang PostgreSQL lokal yang memakai port default `5432`, cukup ubah `DB_PORT` pada file lokal **`.env`** ke port kosong (misal `5434`):
> ```ini
> DB_PORT=5434
> ```
> `docker-compose.yml` membaca `${DB_PORT:-5432}` secara dinamis sehingga port container terpetakan ke `5434:5432` tanpa mengubah kode repositori.

### Langkah 6: Jalankan Migrasi Basis Data (Alembic)
Terapkan skema 9 tabel relasional ke basis data PostgreSQL:
```powershell
flask db upgrade
```

### Langkah 7: Jalankan Seeder Basis Data
Inisialisasi basis data secara dinamis dari dataset asli dan model terlatih:
```powershell
python seed.py
```
*(Perintah ini mengekstrak 42 kecamatan di 5 kota administrasi, mengkalkulasi 47 entitas statistik pasar dari `jakarta_house_v3.csv`, mendaftarkan model utama `v1.0.0`, serta menginisialisasi akun resmi).*

### Langkah 8: Jalankan Server Pengembangan Flask
```powershell
python run.py
```
Aplikasi akan aktif di `http://localhost:5000`.

---

## 🐳 Menjalankan via Docker Compose

Untuk menjalankan seluruh stack (PostgreSQL + Flask Backend) secara terisolasi dalam kontainer Docker:

```powershell
# Jalankan seluruh stack
docker-compose up --build -d

# Periksa status kontainer
docker-compose ps

# Eksekusi migrasi & seeding di dalam kontainer
docker-compose exec backend flask db upgrade
docker-compose exec backend python seed.py

# Hentikan stack
docker-compose down
```

---

## 🔑 Konfigurasi Kredensial Seeder & Rotasi Password

Demi keamanan repositori publik, **tidak ada kata sandi bawaan yang di-hardcode** pada `seed.py`. Pastikan variabel berikut tersedia di `.env` (atau Environment Variables produksi) sebelum menjalankan `python seed.py`:

### 1. Akun Web Admin Console (`http://localhost:5000/admin/login`)
* **Daftar Username Resmi:** `admin_hanif` (`hanif@houseprice.id`), `admin_nuril`, `admin_abidau`, `admin_pingka`, `admin_jasmine`
* **Kata Sandi:** Dibaca dari variabel environment `SEED_ADMIN_PASSWORD` (minimal 8 karakter).
* **Rotasi Password di Produksi / Lokal:** Gunakan perintah Flask CLI tanpa menyentuh SQL manual:
  ```bash
  flask reset-admin-password --identity admin_hanif
  # Atau untuk memperbarui seluruh admin aktif sekaligus:
  flask reset-admin-password --all
  ```

### 2. Akun Pengguna Mobile Demo (Opsional untuk Lokal / CI)
* Aktif hanya jika `SEED_DEMO_USERS=true` pada `.env`, dengan kata sandi dari `SEED_USER_PASSWORD` (biarkan `false` di lingkungan produksi).
* **Email Demo:** `budi.santoso@gmail.com`, `siti.rahma@gmail.com`, `kevin.wijaya@gmail.com`

---

## 📡 Daftar Endpoint RESTful API & Web Admin

Seluruh kontrak RESTful API mengacu pada spesifikasi OpenAPI 3.0 ([`docs/docs/api/openapi.yaml`](docs/docs/api/openapi.yaml)):

### 🔐 1. Authentication & Profile (`/api/v1/auth`)
| Method | Endpoint | Proteksi | Deskripsi |
| :---: | :--- | :---: | :--- |
| `POST` | `/api/v1/auth/register` | Publik | Registrasi akun baru (Bcrypt 12 rounds, validasi `confirm_password`, trigger welcome notif). |
| `POST` | `/api/v1/auth/login` | Publik | Otentikasi masuk pengguna & penerbitan Bearer Token JWT HS256. |
| `GET` | `/api/v1/auth/me` | Bearer Token | Mengambil identitas profil pengguna yang sedang login. |
| `PUT` | `/api/v1/auth/profile` | Bearer Token | Memperbarui nama/telepon atau ganti password (mencabut token JWT lama via `token_version`). |
| `POST` | `/api/v1/auth/fcm-token` | Bearer Token | Menyinkronkan token perangkat Firebase Cloud Messaging (`fcm_token`). |
| `POST` | `/api/v1/auth/logout` | Bearer Token | Mencabut seluruh sesi token JWT aktif (`token_version += 1`) dan mengosongkan `fcm_token`. |

### 🧠 2. Prediction & Intelligence (`/api/v1/predict`)
| Method | Endpoint | Proteksi | Deskripsi |
| :---: | :--- | :---: | :--- |
| `POST` | `/api/v1/predict` | Bearer Token | Inferensi estimasi harga properti, batas wajar $\pm 10\%$, dan rekam telemetri ke `prediction_logs`. |
| `GET` | `/api/v1/predict/history` | Bearer Token | Riwayat estimasi pengguna aktif (paginasi `limit` & `offset`, isolasi ketat per `user_id`). |

### 📍 3. Master Data & Market Statistics (`/api/v1`)
| Method | Endpoint | Proteksi | Deskripsi |
| :---: | :--- | :---: | :--- |
| `GET` | `/api/v1/locations` | Publik | Data wilayah (kota, kecamatan, serta `njop_per_m2` per kecamatan) hasil sinkronisasi model aktif. |
| `GET` | `/api/v1/market-statistics` | Publik | Rata-rata harga pasar properti per $m^2$ dengan filter query parameter `?city=` dan `?district=`. |

### 🔔 4. In-App Notifications (`/api/v1/notifications`)
| Method | Endpoint | Proteksi | Deskripsi |
| :---: | :--- | :---: | :--- |
| `GET` | `/api/v1/notifications` | Bearer Token | Daftar notifikasi milik akun aktif (mendukung `?unread_only=true`) + kalkulasi `unread_count`. |
| `PATCH` | `/api/v1/notifications/<uuid:id>/read` | Bearer Token | Menandai satu pesan notifikasi telah dibaca (proteksi kepemilikan akun anti-IDOR). |
| `PATCH` | `/api/v1/notifications/read-all` | Bearer Token | Menandai seluruh notifikasi belum dibaca milik akun aktif sebagai telah dibaca. |

### ⚙️ 5. Monitoring, Health & Web Admin (`/admin` & `/health`)
| Method | Endpoint | Proteksi | Deskripsi |
| :---: | :--- | :---: | :--- |
| `GET` | `/health` | Publik | Healthcheck backend & validasi *heartbeat query* koneksi PostgreSQL (`SELECT 1`). |
| `GET`/`POST` | `/admin/login` | Publik | Halaman login *Split Glass Portal* administrator (dilindungi CSRF & rate limiter). |
| `POST` | `/admin/logout` | Admin Session | Keluar dari sesi administrator (khusus metode `POST` + CSRF) & catat audit log. |
| `GET` | `/admin/dashboard` | Admin Session | Dashboard pemantauan metrik model ML, grafik telemetri, Live Workbench, & Dataset Manager. |
| `POST` | `/admin/quick-predict` | Admin Session | Simulasi inferensi dari Live Workbench & pencatatan ke `prediction_logs`. |
| `POST` | `/admin/dataset/upload` | Admin Session | Unggah CSV (staging minimal 20 baris), opsi gabung/pisah data lama, & auto-retrain model baru. |
| `POST` | `/admin/switch-model/<uuid:id>` | Admin Session | Mengalihkan model inferensi aktif produksi & menyinkronkan ulang lokasi/statistik pasar. |
| `POST` | `/admin/delete-model/<uuid:id>` | Admin Session | Menghapus model non-utama beserta artefak `.pkl` dan dataset yang sudah tidak terpakai. |
| `POST` | `/admin/retrain` | Admin Session | Memicu retraining model (mendukung form dashboard & respon JSON `201 Created`). |
| `POST` | `/admin/notifications/broadcast` | Admin Session | Mengirim siaran pengumuman *in-app* + push FCM ke seluruh pengguna aktif. |

---

## 🧪 Otomasi Pengujian Mutu (Pytest & CI)

Setiap `push` atau `pull_request` ke branch `develop` dan `main` memicu pipeline otomatis GitHub Actions ([`.github/workflows/backend-ci.yml`](.github/workflows/backend-ci.yml)) yang menjalankan `flake8` linter, `flask db upgrade`, `python seed.py`, **53 test case `pytest`** di PostgreSQL 15-alpine, dan `docker build`.

Untuk menjalankan seluruh test suite secara lokal (memerlukan PostgreSQL aktif):
```powershell
pytest --verbose --cov=app tests/
```

### Cakupan 53 Kasus Uji (`tests/`)
| File Test | Jumlah | Cakupan Pengujian |
| :--- | :---: | :--- |
| `tests/test_admin_dataset.py` | **17** | Dashboard & Dataset Manager, unggah CSV/biner, gabung/pisah dataset, sinkronisasi lokasi & anti-orphan metadata, staging `< 20` baris, normalisasi preprocessing, proteksi CSRF/POST logout, guard split/Adj-$R^2$, retrain/switch/delete model, dan broadcast notifikasi. |
| `tests/test_notifications_and_profile_api.py` | **10** | Update profil, validasi telepon register, ganti password + pencabutan token, sinkronisasi FCM token, logout (`token_version`), filter/read-all notifikasi, serta dispatch push FCM & cleanup token usang. |
| `tests/test_predict_api.py` | **6** | Proteksi Strict Gate `401`, validasi skema `400`, penolakan `bool`/`NaN`/wilayah `> 50` karakter, rentang toleransi $\pm 10\%$, dan isolasi riwayat per pengguna. |
| `tests/test_fcm_service.py` | **6** | Parsing kredensial Firebase (JSON/Base64), flag `TESTING`/`force`, stringifikasi data payload, deteksi `UnregisteredError`, serta deduplikasi & chunking batch $> 500$ token. |
| `tests/test_security_hardening.py` | **6** | Security headers HTTP, validasi secret produksi, penolakan password non-string/`> 72` karakter, rate limiting (`429`), batas payload (`413`), dan penolakan sesi admin non-aktif. |
| `tests/test_auth_api.py` | **4** | Siklus registrasi, login JWT, validasi `/auth/me`, dan healthcheck DB `/health`. |
| `tests/test_market_api.py` | **4** | Hierarki `/locations` (`njop_per_m2`) dan filter statistik pasar `?city=` / `?district=`. |
| **Total Keseluruhan** | **53** | **100% Lulus di GitHub Actions CI** |

---

## 📦 Handover Integrasi Model ML (.pkl)

Layer `MLService` pada `app/services/ml_service.py` dirancang modular dan *plug-and-play*:

1. Model utama hasil eksperimen repositori `ml-model-testing` (branch `xgboost_pbl`) menggunakan algoritma **XGBoost + GridSearchCV** (`n_estimators=300`, `max_depth=5`, `learning_rate=0.05`, `subsample=0.8`, `colsample_bytree=1.0`, `gamma=0.1`, `min_child_weight=5`) pada dataset `jakarta_house_v3.csv` (9.533 baris mentah → 8.887 baris bersih dengan fitur `njop/m2` & `total_njop_land`) dengan performa testing **$R^2 = 88{,}79\%$** (`Adjusted R² = 0,8844`), **MAE = Rp 3,21 Miliar** (`Rp 3.212.538.425` / `MAE_log = 0,2484`), dan **RMSE = Rp 16,68 Miliar** (`Rp 16.680.539.056` / `RMSE_log = 0,3661`).
2. Pipeline biner model lengkap (termasuk *ColumnTransformer* One-Hot Encoding dan regressor XGBoost) tersimpan pada direktori:
   ```text
   models_artefacts/house_price_xgb_model.pkl
   models_artefacts/hasil_xgb.pkl
   ```
   *(Model hasil retrain/upload versi baru disimpan terpisah sebagai `house_price_xgb_v1_X_0.pkl` & `hasil_xgb_v1_X_0.pkl` agar artefak utama `v1.0.0` tidak pernah tertimpa).*
3. Saat aplikasi Flask dijalankan atau model dialihkan, `MLService` otomatis memuat berkas model aktif, menormalisasi nama wilayah (`strip()` dan `'Setiabudi'` → `'Setia Budi'`), menghitung `total_njop_land`, dan mengonversi output logaritmik $\log(1 + \text{harga})$ ke nominal Rupiah asli menggunakan `np.expm1`.
4. Jika berkas model tidak ditemukan atau mengalami kendala inferensi, `MLService` secara otomatis beralih (*graceful fallback*) ke kalkulasi estimasi berbasis statistik rata-rata harga pasar per $m^2$.

---

## 📂 Struktur Direktori Proyek

```text
houseprice-backend-ml/
├── .github/                  # Konfigurasi otomasi CI/CD GitHub Actions
│   └── workflows/
│       └── backend-ci.yml    # Pipeline otomatis linter (flake8), migrasi/seed DB, pytest (53 test), & docker build
├── app/
│   ├── blueprints/           # Modular route controllers
│   │   ├── admin/            # Web Admin console (/admin)
│   │   ├── auth/             # Autentikasi JWT, profil & FCM token (/api/v1/auth)
│   │   ├── market/           # Master lokasi & statistik pasar (/api/v1)
│   │   ├── notifications/    # Notifikasi in-app (/api/v1/notifications)
│   │   └── predict/          # Inferensi ML & riwayat (/api/v1/predict)
│   ├── middlewares/          # Security guards (@token_required & rate_limit.py)
│   ├── models/               # SQLAlchemy PostgreSQL schema models (9 tabel)
│   ├── services/             # MLService, TrainingService, DatasetService, NotificationService, FcmPushService
│   ├── static/               # Aset statis Web Admin (favicon.svg Roofline Analytics)
│   ├── templates/admin/      # Antarmuka Web Admin (login.html, dashboard.html)
│   ├── __init__.py           # Flask Application Factory (create_app) & CLI commands
│   ├── config.py             # Konfigurasi environment & validasi secret produksi
│   └── extensions.py         # Ekstensi SQLAlchemy, Bcrypt, Migrate, CORS
├── docs/                     # Submodule Git dokumentasi terpusat (houseprice-docs)
├── migrations/               # Berkas migrasi DDL Alembic
├── models_artefacts/         # Direktori penyimpanan biner model & evaluasi ML
├── tests/                    # Pytest automated test suites (53 test cases)
├── uploads/datasets/         # Direktori penyimpanan unggahan dataset CSV
├── .env.example              # Template variabel lingkungan publik
├── .gitignore                # Aturan penyaringan file sensitif Git
├── docker-compose.yml        # Orkestrasi Docker multi-service (db & backend)
├── Dockerfile                # Konfigurasi container Gunicorn Flask (Python 3.13-slim)
├── README.md                 # Panduan instalasi dan dokumentasi teknis ini
├── requirements.txt          # Daftar dependensi paket Python
├── run.py                    # Entrypoint eksekusi lokal server Flask
└── seed.py                   # Skrip seeder mandiri 9 tabel basis data
```

---

## 👥 Tim Pengembang (PBL TI-3G Polinema)

* **Abdul Rahman Hanif Darmawan (@abdulrahmanhanif)** — *Project Manager, QA Integration, Backend & Database Lead*
* **Muhammad Nuril Huda (@nurilhuda)** — *Machine Learning & Networking Engineer*
* **Naufal Abid Aurizky (@naufalabid)** — *Data Preprocessing & Business Logic Engineer*
* **Nurfinka Lailasari (@nurfinkalailasari)** — *QA Lead & Local Storage Engineer*
* **Jasmine Nasywa Nabilah (@jasminenasywa)** — *Mobile UI Designer & Slicing Engineer*

---

<p align="center">
  <b>HousePrice Ecosystem</b> • Dibuat untuk memenuhi evaluasi Proyek Berbasis Produk (PBL) Semester 5<br>
  Jurusan Teknologi Informasi — <b>Politeknik Negeri Malang</b>
</p>
