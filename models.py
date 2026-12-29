from datetime import datetime, date
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()

MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]

ROLES = ["admin", "staff", "viewer"]
ROLE_LABELS = {
    "admin": "Admin — full access, manages users",
    "staff": "Staff — record payments, expenses & Bajaj entries",
    "viewer": "Viewer — read-only (statements & reports)",
}


class User(UserMixin, db.Model):
    __tablename__ = "users"

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="viewer")
    active = db.Column(db.Boolean, default=True, nullable=False)
    must_change_password = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    # Flask-Login uses get_id()/is_active automatically from UserMixin + this column
    def get_id(self):
        return str(self.id)

    @property
    def is_active(self):  # overrides UserMixin default (always True)
        return self.active

    @property
    def is_admin(self):
        return self.role == "admin"

    @property
    def can_edit(self):
        return self.role in ("admin", "staff")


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
    rates = db.relationship(
        "ContributionRate", backref="contributor", cascade="all, delete-orphan", lazy="dynamic"
    )

    def payment_for(self, year, month):
        return self.payments.filter_by(year=year, month=month).first()

    def total_paid(self, year=None):
        q = self.payments
        if year:
            q = q.filter_by(year=year)
        return sum(p.total_paid for p in q)

    def total_expected(self, year=None):
        q = self.payments
        if year:
            q = q.filter_by(year=year)
        total = 0
        for p in q:
            total += float(p.amount)
        return total

    def outstanding(self, year=None):
        q = self.payments
        if year:
            q = q.filter_by(year=year)
        return sum(p.outstanding_amount for p in q)

    def rate_on(self, year, month):
        """The monthly rate that applied for a given year/month, based on rate-change
        history. Falls back to the current monthly_amount if no history exists yet."""
        target = year * 12 + month
        best = None
        for r in self.rates:
            key = r.effective_from.year * 12 + r.effective_from.month
            if key <= target and (best is None or key > (best.effective_from.year * 12 + best.effective_from.month)):
                best = r
        return float(best.amount) if best else float(self.monthly_amount)

    @property
    def current_rate(self):
        today = date.today()
        return self.rate_on(today.year, today.month)

    @property
    def current_rate_obj(self):
        """The ContributionRate row actually in effect today — distinct from the
        most recently *added* row, which may be a future-dated rate change that
        hasn't started yet. None if no rate history exists."""
        today = date.today()
        target = today.year * 12 + today.month
        best = None
        for r in self.rates:
            key = r.effective_from.year * 12 + r.effective_from.month
            if key <= target and (best is None or key > (best.effective_from.year * 12 + best.effective_from.month)):
                best = r
        return best

    @property
    def current_rate_id(self):
        r = self.current_rate_obj
        return r.id if r else None

    @property
    def rate_history(self):
        return sorted(self.rates, key=lambda r: r.effective_from, reverse=True)


class ContributionRate(db.Model):
    """History of monthly-contribution rate changes for a contributor."""
    __tablename__ = "contribution_rates"

    id = db.Column(db.Integer, primary_key=True)
    contributor_id = db.Column(db.Integer, db.ForeignKey("contributors.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    effective_from = db.Column(db.Date, nullable=False)
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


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
    # Legacy fields — superseded by PaymentInstalment (below), which supports
    # partial/instalment payments. Kept only so no old data is lost; a one-off
    # migration copies any already-marked-paid row into a matching instalment,
    # and nothing else reads these two columns any more.
    paid = db.Column(db.Boolean, default=False, nullable=False)
    paid_on = db.Column(db.Date)
    note = db.Column(db.String(255))

    instalments = db.relationship(
        "PaymentInstalment", backref="payment", cascade="all, delete-orphan",
        lazy="dynamic", order_by="PaymentInstalment.paid_date",
    )

    @property
    def month_name(self):
        return MONTH_NAMES[self.month - 1]

    @property
    def total_paid(self):
        return sum(float(i.amount) for i in self.instalments)

    @property
    def outstanding_amount(self):
        return max(float(self.amount) - self.total_paid, 0.0)

    @property
    def status(self):
        paid, due = self.total_paid, float(self.amount)
        if paid <= 0.0001:
            return "unpaid"
        if paid + 0.01 >= due:
            return "paid"
        return "partial"

    @property
    def last_paid_on(self):
        last = self.instalments.order_by(None).order_by(db.desc("paid_date")).first()
        return last.paid_date if last else None


class PaymentInstalment(db.Model):
    """One instalment paid toward a contributor's monthly due. A Payment can have
    several of these until its outstanding_amount reaches zero — the same
    partial/instalment pattern as DepositRepayment and CreditPayment below."""
    __tablename__ = "payment_instalments"

    id = db.Column(db.Integer, primary_key=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("payments.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    paid_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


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


class RentalPeriod(db.Model):
    """One rental charge for the Bajaj — it's rented out for a fixed period
    (every other day, by default) at a fixed rate. Periods are auto-generated
    going forward from the rental's start date, and each one can be paid in
    full or in instalments (partial payments), same pattern as Payment/
    PaymentInstalment for contributor dues."""
    __tablename__ = "rental_periods"
    __table_args__ = (
        db.UniqueConstraint("period_start", name="uq_rental_period_start"),
    )

    id = db.Column(db.Integer, primary_key=True)
    period_start = db.Column(db.Date, nullable=False)
    period_end = db.Column(db.Date, nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)  # due for this period
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    instalments = db.relationship(
        "RentalInstalment", backref="period", cascade="all, delete-orphan",
        lazy="dynamic", order_by="RentalInstalment.paid_date",
    )

    @property
    def total_paid(self):
        return sum(float(i.amount) for i in self.instalments)

    @property
    def outstanding_amount(self):
        return max(float(self.amount) - self.total_paid, 0.0)

    @property
    def status(self):
        paid, due = self.total_paid, float(self.amount)
        if paid <= 0.0001:
            return "unpaid"
        if paid + 0.01 >= due:
            return "paid"
        return "partial"

    @property
    def last_paid_on(self):
        last = self.instalments.order_by(None).order_by(db.desc("paid_date")).first()
        return last.paid_date if last else None


class RentalInstalment(db.Model):
    """One instalment paid toward a RentalPeriod's due. A period can have
    several of these (full or partial) until its outstanding_amount reaches
    zero."""
    __tablename__ = "rental_instalments"

    id = db.Column(db.Integer, primary_key=True)
    period_id = db.Column(db.Integer, db.ForeignKey("rental_periods.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    paid_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    @property
    def description(self):
        p = self.period
        label = f"Rental income ({p.period_start.strftime('%d %b')}–{p.period_end.strftime('%d %b %Y')})"
        return f"{label} — {self.note}" if self.note else label


class Depositor(db.Model):
    """A person who places short-term deposits with the collection. Kept as its
    own simple list, separate from monthly Contributors, since not everyone who
    deposits is necessarily a monthly contributor (and vice versa)."""
    __tablename__ = "depositors"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    deposits = db.relationship(
        "Deposit", backref="depositor", cascade="all, delete-orphan", lazy="dynamic"
    )


class Deposit(db.Model):
    """A short-term, interest-free deposit (loan) a depositor gives to the
    collection — e.g. to cover a temporary cash shortfall — to be repaid later
    at the same amount, optionally in instalments. Tracked separately from
    monthly contributions, and kept out of the Dashboard/reports'
    collected-expenses-net figures, since it's a liability (money owed back)
    rather than income.

    Note: the legacy `repaid`/`repaid_date` columns below are no longer used —
    repayment status is now computed from the `repayments` instalments instead,
    which support partial repayment. The columns are kept (always False/None
    going forward) purely so existing database rows don't need a migration."""
    __tablename__ = "deposits"

    id = db.Column(db.Integer, primary_key=True)
    depositor_id = db.Column(db.Integer, db.ForeignKey("depositors.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    deposit_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
    repaid = db.Column(db.Boolean, default=False, nullable=False)  # legacy, unused
    repaid_date = db.Column(db.Date)  # legacy, unused
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    repayments = db.relationship(
        "DepositRepayment", backref="deposit", cascade="all, delete-orphan",
        lazy="dynamic", order_by="DepositRepayment.paid_date",
    )

    @property
    def total_repaid(self):
        return sum(float(r.amount) for r in self.repayments)

    @property
    def outstanding_amount(self):
        return round(float(self.amount) - self.total_repaid, 2)

    @property
    def status(self):
        if self.outstanding_amount <= 0.0001:
            return "repaid"
        if self.total_repaid > 0:
            return "partial"
        return "outstanding"


class DepositRepayment(db.Model):
    """One instalment paid back against a Deposit. A deposit can have several
    of these until its outstanding_amount reaches zero."""
    __tablename__ = "deposit_repayments"

    id = db.Column(db.Integer, primary_key=True)
    deposit_id = db.Column(db.Integer, db.ForeignKey("deposits.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    paid_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Creditor(db.Model):
    """A person or supplier the collection owes money to — e.g. someone who paid
    for something on the group's behalf, or supplied goods/services on credit.
    Kept as its own simple list, separate from Contributors and from Depositors."""
    __tablename__ = "creditors"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    # Flags this borrower as *the* Bajaj tuk-tuk business, so its loans/repayments
    # also show up on the Bajaj side's own Cash Account (see _bajaj_cash_txns in
    # app.py) — the one place the two sides of the collection's books overlap.
    is_bajaj = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    credits = db.relationship(
        "Credit", backref="creditor", cascade="all, delete-orphan", lazy="dynamic"
    )


class Credit(db.Model):
    """An amount owed to a creditor — e.g. money they paid out or goods/services
    supplied on credit — to be paid back later at the same amount (no interest),
    optionally in instalments. Tracked separately from the Dashboard/reports'
    collected-expenses-net figures, since it's a liability (money the collection
    owes), not an expense until paid.

    Note: the legacy `paid`/`paid_date` columns below are no longer used — paid
    status is now computed from the `payments` instalments instead, which
    support partial payment. The columns are kept (always False/None going
    forward) purely so existing database rows don't need a migration."""
    __tablename__ = "credits"

    id = db.Column(db.Integer, primary_key=True)
    creditor_id = db.Column(db.Integer, db.ForeignKey("creditors.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    credit_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
    paid = db.Column(db.Boolean, default=False, nullable=False)  # legacy, unused
    paid_date = db.Column(db.Date)  # legacy, unused
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    payments = db.relationship(
        "CreditPayment", backref="credit", cascade="all, delete-orphan",
        lazy="dynamic", order_by="CreditPayment.paid_date",
    )

    @property
    def total_paid(self):
        return sum(float(p.amount) for p in self.payments)

    @property
    def outstanding_amount(self):
        return round(float(self.amount) - self.total_paid, 2)

    @property
    def status(self):
        if self.outstanding_amount <= 0.0001:
            return "paid"
        if self.total_paid > 0:
            return "partial"
        return "outstanding"


class CreditPayment(db.Model):
    """One instalment paid against a Credit. A credit can have several of
    these until its outstanding_amount reaches zero."""
    __tablename__ = "credit_payments"

    id = db.Column(db.Integer, primary_key=True)
    credit_id = db.Column(db.Integer, db.ForeignKey("credits.id"), nullable=False)
    amount = db.Column(db.Numeric(10, 2), nullable=False, default=0)
    paid_date = db.Column(db.Date, nullable=False, default=date.today)
    note = db.Column(db.String(255))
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


class ActivityLog(db.Model):
    """Append-only audit trail: who did what, and when. Covers every add/edit/
    delete action across the app (contributors, payments, expenses, deposits,
    loans, Bajaj entries, user admin, etc.) so an admin can see who did what.
    username is a snapshot, not just a foreign key, so the entry still reads
    sensibly even if the user account is later deleted."""
    __tablename__ = "activity_log"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    username = db.Column(db.String(80), nullable=False)
    action = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    user = db.relationship("User")
