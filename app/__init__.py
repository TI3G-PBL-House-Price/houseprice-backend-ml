import click
from flask import Flask, redirect, url_for, jsonify, flash, request
from werkzeug.middleware.proxy_fix import ProxyFix
from app.config import Config
from app.extensions import db, bcrypt, migrate, cors

def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    if hasattr(config_class, "validate_runtime_security"):
        config_class.validate_runtime_security(app.config)

    # Hormati header reverse proxy (Traefik/Nginx pada Coolify) untuk remote_addr & https
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    # Inisialisasi Ekstensi
    db.init_app(app)
    bcrypt.init_app(app)
    migrate.init_app(app, db)
    cors.init_app(app, resources={r"/api/*": {"origins": app.config.get("ALLOWED_ORIGINS", "*")}})

    # Impor Model Basis Data (agar terdaftar di metadata SQLAlchemy & Flask-Migrate)
    with app.app_context():
        from . import models
        # Preload artefak model ML ke memori (in-memory caching warm-up)
        try:
            from app.services.ml_service import MLService
            MLService.get_model()
        except Exception:
            pass

    # Registrasi Blueprint
    from app.blueprints.auth.routes import auth_bp
    from app.blueprints.predict.routes import predict_bp
    from app.blueprints.notifications.routes import notifications_bp
    from app.blueprints.market.routes import market_bp
    from app.blueprints.admin.routes import admin_bp

    app.register_blueprint(auth_bp, url_prefix="/api/v1/auth")
    app.register_blueprint(predict_bp, url_prefix="/api/v1/predict")
    app.register_blueprint(notifications_bp, url_prefix="/api/v1/notifications")
    app.register_blueprint(market_bp, url_prefix="/api/v1")
    app.register_blueprint(admin_bp, url_prefix="/admin")

    # Template Filter untuk Waktu Indonesia Barat (WIB / UTC+7)
    from datetime import timezone, timedelta
    WIB = timezone(timedelta(hours=7))

    @app.template_filter("wib")
    def format_wib(dt, fmt="%Y-%m-%d %H:%M:%S"):
        if not dt:
            return "-"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(WIB).strftime(fmt)

    @app.after_request
    def _apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        return response

    @app.errorhandler(413)
    def _handle_payload_too_large(_error):
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({
                "status": "error",
                "error_code": "PAYLOAD_TOO_LARGE",
                "message": "Ukuran data atau berkas melebihi batas maksimal server (16 MB).",
            }), 413
        flash("Ukuran berkas melebihi batas maksimal 16 MB.", "danger")
        return redirect(url_for("admin.dashboard"))

    @app.route("/", methods=["GET"])
    def index():
        return redirect(url_for("admin.dashboard"))

    @app.route("/health", methods=["GET"])
    def health_check():
        db_status = "healthy"
        try:
            db.session.execute(db.text("SELECT 1"))
        except Exception:
            db_status = "unhealthy"

        return {
            "status": "ok" if db_status == "healthy" else "degraded",
            "message": "HousePrice API is operational",
            "services": {
                "database": db_status,
                "api": "healthy"
            }
        }, (200 if db_status == "healthy" else 503)

    @app.cli.command("reset-admin-password")
    @click.option("--identity", default="", help="Username atau email admin yang ingin direset password-nya.")
    @click.option("--all", "reset_all", is_flag=True, help="Reset seluruh akun admin aktif secara bersamaan.")
    @click.option("--password", default="", help="Password baru (8-72 karakter; jika kosong akan diminta interaktif).")
    def reset_admin_password(identity, reset_all, password):
        """Merotasi password administrator di basis data secara aman."""
        from app.models.admin import Admin

        cleaned_identity = (identity or "").strip().lower()
        if bool(cleaned_identity) == bool(reset_all):
            raise click.UsageError("Tentukan tepat satu opsi: --identity <username/email> atau --all.")

        raw_password = password
        if not raw_password:
            raw_password = click.prompt(
                "Password admin baru (8-72 karakter)",
                hide_input=True,
                confirmation_prompt=True,
            )

        if len(raw_password) < 8 or len(raw_password) > 72:
            raise click.ClickException("Password harus terdiri dari 8 hingga 72 karakter.")

        if reset_all:
            targets = Admin.query.filter_by(is_active=True).all()
        else:
            admin = Admin.query.filter(
                (db.func.lower(Admin.email) == cleaned_identity)
                | (db.func.lower(Admin.username) == cleaned_identity)
            ).first()
            targets = [admin] if admin else []

        if not targets:
            raise click.ClickException("Akun administrator tidak ditemukan.")

        new_hash = bcrypt.generate_password_hash(raw_password, rounds=12).decode("utf-8")
        for target in targets:
            target.password_hash = new_hash
        db.session.commit()

        updated_names = ", ".join(target.username for target in targets)
        click.echo(f"[OK] Password berhasil diperbarui untuk akun admin: {updated_names}")

    return app
