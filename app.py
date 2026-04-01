import os
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_file, url_for
from flask_migrate import Migrate
from sqlalchemy import and_, update
from sqlalchemy.orm import joinedload

from models import Claim, ScanType, Treasure, db
from utils import generate_qr_png_file, generate_secret_token, haversine_distance_meters


def _parse_expiration_input(value: str) -> datetime:
    """Parse admin form expiration: datetime-local (naive local), date-only, or ISO with offset."""
    v = value.strip()
    if not v:
        raise ValueError("empty expiration")
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", v):
        v = v + ":00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        d = datetime.strptime(v, "%Y-%m-%d").date()
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        local_tz = datetime.now().astimezone().tzinfo or timezone.utc
        dt = dt.replace(tzinfo=local_tz)
    return dt.astimezone(timezone.utc)


def _to_utc_aware(dt: datetime) -> datetime:
    """SQLite often returns naive datetimes; normalize so comparisons with UTC now are valid."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _default_database_uri() -> str:
    app_env = os.getenv("APP_ENV", "development").lower()
    use_docker = os.getenv("USE_DOCKER", "false").lower() == "true"

    if app_env == "development" and not use_docker:
        return "sqlite:///treasure_dev.db"

    return "postgresql+psycopg2://postgres:postgres@db:5432/treasure_db"


def create_app() -> Flask:
    load_dotenv()
    app = Flask(__name__)

    app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv(
        "DATABASE_URL", _default_database_uri()
    )
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    app.config["ADMIN_KEY"] = os.getenv("ADMIN_KEY", "dev-admin-key")
    app.config["MAX_CLAIM_DISTANCE_METERS"] = float(os.getenv("MAX_CLAIM_DISTANCE_METERS", "50"))
    app.config["SKIP_LOCATION_CLAIM"] = os.getenv("APP_ENV", "development").lower() == "development"

    db.init_app(app)
    Migrate(app, db)
    register_routes(app)

    # For local SQLite development, auto-create schema without requiring migrations.
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:///"):
        with app.app_context():
            db.create_all()

    return app


def _admin_authorized(app: Flask) -> bool:
    return request.args.get("admin_key") == app.config["ADMIN_KEY"]


def register_routes(app: Flask) -> None:
    @app.get("/")
    def index():
        return redirect(url_for("admin_dashboard"))

    @app.route("/admin/dashboard", methods=["GET", "POST"])
    def admin_dashboard():
        if not _admin_authorized(app):
            return jsonify({"error": "Unauthorized admin access"}), 401

        if request.method == "POST":
            payout_amount = request.form.get("payout_amount", "").strip()
            expiration_date_part = request.form.get("expiration_date", "").strip()
            expiration_time_part = request.form.get("expiration_time", "").strip()
            latitude = request.form.get("latitude", "").strip()
            longitude = request.form.get("longitude", "").strip()
            scan_type = request.form.get("scan_type", "ONE_TIME").strip().upper()

            try:
                payout_decimal = Decimal(payout_amount)
                if not expiration_date_part or not expiration_time_part:
                    raise ValueError("missing expiration")
                if len(expiration_time_part) == 5:
                    expiration_time_part = expiration_time_part + ":00"
                expiration_dt = _parse_expiration_input(
                    f"{expiration_date_part}T{expiration_time_part}"
                )
                lat_float = float(latitude)
                lon_float = float(longitude)
                scan_type_enum = ScanType[scan_type]
            except (InvalidOperation, ValueError, KeyError):
                return jsonify({"error": "Invalid form data"}), 400

            secret_token = generate_secret_token()
            treasure = Treasure(
                payout_amount=payout_decimal,
                expiration_date=expiration_dt,
                latitude=lat_float,
                longitude=lon_float,
                scan_type=scan_type_enum,
                secret_token=secret_token,
            )
            db.session.add(treasure)
            db.session.commit()

            claim_url = url_for(
                "claim_page",
                treasure_id=str(treasure.id),
                token=secret_token,
                _external=True,
            )
            qr_path = Path(app.root_path) / "static" / "qrcodes" / f"{treasure.id}.png"
            generate_qr_png_file(claim_url, qr_path)

            return redirect(url_for("admin_dashboard", admin_key=request.args.get("admin_key")))

        treasures = Treasure.query.order_by(Treasure.created_at.desc()).all()
        return render_template(
            "admin.html",
            treasures=treasures,
            admin_key=request.args.get("admin_key"),
        )

    @app.get("/admin/claims")
    def admin_claims():
        if not _admin_authorized(app):
            return jsonify({"error": "Unauthorized admin access"}), 401

        claims = (
            Claim.query.options(joinedload(Claim.treasure))
            .order_by(Claim.created_at.desc())
            .all()
        )
        return render_template(
            "admin_claims.html",
            claims=claims,
            admin_key=request.args.get("admin_key"),
        )

    @app.get("/admin/qr/<treasure_id>")
    def download_qr(treasure_id: str):
        if not _admin_authorized(app):
            return jsonify({"error": "Unauthorized admin access"}), 401

        qr_path = Path(app.root_path) / "static" / "qrcodes" / f"{treasure_id}.png"
        if not qr_path.exists():
            return jsonify({"error": "QR image not found"}), 404
        return send_file(qr_path, mimetype="image/png", as_attachment=True)

    @app.get("/claim/<treasure_id>")
    def claim_page(treasure_id: str):
        token = request.args.get("token", "")
        return render_template(
            "claim.html",
            treasure_id=treasure_id,
            token=token,
            skip_location_check=app.config["SKIP_LOCATION_CLAIM"],
        )

    @app.post("/claim/<treasure_id>")
    def claim_treasure(treasure_id: str):
        try:
            treasure_uuid = UUID(treasure_id)
        except ValueError:
            return jsonify({"error": "Invalid treasure id"}), 400

        payload = request.get_json(silent=True) or {}
        token = payload.get("token", "")
        user_lat = payload.get("latitude")
        user_lon = payload.get("longitude")
        full_name = (payload.get("full_name") or "").strip()
        payout_contact = (payload.get("payout_contact") or "").strip()

        if not full_name or len(full_name) < 2:
            return jsonify({"error": "Full name is required"}), 400
        if len(full_name) > 200:
            return jsonify({"error": "Full name is too long"}), 400
        if not payout_contact or len(payout_contact) < 5:
            return jsonify({"error": "Phone or account number is required"}), 400
        if len(payout_contact) > 120:
            return jsonify({"error": "Phone or account number is too long"}), 400

        skip_location = app.config["SKIP_LOCATION_CLAIM"]
        if not skip_location:
            if user_lat is None or user_lon is None:
                return jsonify({"error": "Missing location"}), 400

        treasure = Treasure.query.filter_by(id=treasure_uuid).first()
        if not treasure:
            return jsonify({"error": "Treasure not found"}), 404
        if token != treasure.secret_token:
            return jsonify({"error": "Invalid token"}), 403
        if not treasure.is_active:
            return jsonify({"error": "Treasure is not active"}), 400

        now_utc = datetime.now(timezone.utc)
        now_utc_naive = now_utc.replace(tzinfo=None)
        if _to_utc_aware(treasure.expiration_date) <= now_utc:
            return jsonify({"error": "Treasure expired"}), 400

        if not skip_location:
            distance_meters = haversine_distance_meters(
                float(user_lat), float(user_lon), treasure.latitude, treasure.longitude
            )
            if distance_meters > app.config["MAX_CLAIM_DISTANCE_METERS"]:
                return jsonify(
                    {"error": "Location out of range", "distance_meters": distance_meters}
                ), 400

        if treasure.scan_type == ScanType.ONE_TIME:
            # SQLite: naive UTC in DB and ORM sync; Postgres: use timezone-aware bound values.
            expiry_after = (
                now_utc_naive
                if db.engine.dialect.name == "sqlite"
                else now_utc
            )
            update_stmt = (
                update(Treasure)
                .where(
                    and_(
                        Treasure.id == treasure_uuid,
                        Treasure.total_scans == 0,
                        Treasure.is_active.is_(True),
                        Treasure.expiration_date > expiry_after,
                    )
                )
                .values(total_scans=Treasure.total_scans + 1)
            )
            result = db.session.execute(
                update_stmt,
                execution_options={"synchronize_session": False},
            )
            if result.rowcount != 1:
                db.session.rollback()
                return jsonify({"error": "Treasure already claimed"}), 409
            db.session.add(
                Claim(
                    treasure_id=treasure_uuid,
                    full_name=full_name,
                    payout_contact=payout_contact,
                )
            )
            db.session.commit()
        else:
            treasure.total_scans += 1
            db.session.add(
                Claim(
                    treasure_id=treasure_uuid,
                    full_name=full_name,
                    payout_contact=payout_contact,
                )
            )
            db.session.commit()

        return jsonify(
            {
                "success": True,
                "treasure_id": str(treasure.id),
                "payout_amount": str(treasure.payout_amount),
            }
        )


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
