from datetime import datetime, date
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


class Contributor(db.Model):
    __tablename__ = "contributors"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    monthly_amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    phone = db.Column(db.String(50))
    notes = db.Column(db.String(255))
    active = db.Column(db.Boolean, default=True, nullable=False)
    joined_on = db.Column(db.Date, default=date.today)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    payments = db.relationship(
        "Payment", backref="contributor", cascade="all, delete-orphan", lazy="dynamic"
    )

    def payment_for(self, year, month):
        return self.payments.filter_by(year=year, month=month).first()

    def total_paid(self, year=None):
        q = self.payments.filter_by(paid=True)
        if year:
            q = q.filter_by(year=year)
        total = 0
        for p in q:
            total += float(p.amount)
        return total

    def total_expected(self, year=None):
        q = self.payments
        if year:
            q = q.filter_by(year=year)
        total = 0
        for p in q:
            total += float(p.amount)
        return total

    def outstanding(self, year=None):
        q = self.payments.filter_by(paid=False)
        if year:
            q = q.filter_by(year=year)
        total = 0
        for p in q:
            total += float(p.amount)
        return total


class Payment(db.Model):
    __tablename__ = "payments"
    __table_args__ = (
        db.UniqueConstraint("contributor_id", "year", "month", name="uq_contributor_month"),
    )

    id = db.Column(db.Integer, primary_key=True)
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=False)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)  # 1-12
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)  # amount due that month
    paid = db.Column(db.Boolean, default=False, nullable=False)
    paid_on = db.Column(db.Date)
    note = db.Column(db.String(255))

    @property
    def month_name(self):
        return MONTH_NAMES[self.month - 1]


class Expense(db.Model):
    __tablename__ = "expenses"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, default=date.today)
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(100), default="General")
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# ------------------------------------------------------------- Bajaj -------
class VehicleIncome(db.Model):
    """Daily income for the group's Bajaj (tuk-tuk)."""
    __tablename__ = "vehicle_income"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, default=date.today)
    description = db.Column(db.String(255))
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class VehicleExpense(db.Model):
    """Daily running expenses for the group's Bajaj (fuel, repairs, etc.)."""
    __tablename__ = "vehicle_expenses"

    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, nullable=False, default=date.today)
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(100), default="Fuel")
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class FixedAsset(db.Model):
    """Capital assets owned by the group, e.g. the Bajaj itself."""
    __tablename__ = "fixed_assets"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    description = db.Column(db.String(255))
    category = db.Column(db.String(100), default="Vehicle")
    cost = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    purchase_date = db.Column(db.Date, nullable=False, default=date.today)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
