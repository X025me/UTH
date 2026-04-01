import enum
import uuid
from decimal import Decimal

from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import CheckConstraint, Numeric, Uuid

db = SQLAlchemy()


class ScanType(enum.Enum):
    ONE_TIME = "ONE_TIME"
    MULTIPLE = "MULTIPLE"


class Treasure(db.Model):
    __tablename__ = "treasures"
    __table_args__ = (
        CheckConstraint("total_scans >= 0", name="ck_treasures_total_scans_non_negative"),
    )

    id = db.Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    payout_amount = db.Column(Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    expiration_date = db.Column(db.DateTime(timezone=True), nullable=False)
    latitude = db.Column(db.Float, nullable=False)
    longitude = db.Column(db.Float, nullable=False)
    scan_type = db.Column(db.Enum(ScanType), nullable=False, default=ScanType.ONE_TIME)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    total_scans = db.Column(db.Integer, nullable=False, default=0)
    secret_token = db.Column(db.String(128), nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now())

    claims = db.relationship("Claim", backref="treasure", lazy=True)


class Claim(db.Model):
    __tablename__ = "claims"

    id = db.Column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    treasure_id = db.Column(Uuid(as_uuid=True), db.ForeignKey("treasures.id"), nullable=False, index=True)
    full_name = db.Column(db.String(200), nullable=False)
    payout_contact = db.Column(db.String(120), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), server_default=db.func.now())
