import os
import io
import secrets as secrets_module
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file
)
from flask_login import (
    LoginManager, login_user, logout_user, login_required, current_user
)
from sqlalchemy import extract
from openpyxl import Workbook
from openpyxl.styles import Font

from calendar import monthrange

from models import (
    db, Contributor, Payment, Expense, MONTH_NAMES, VehicleIncome, VehicleExpense,
    FixedAsset, User, ROLES, ROLE_LABELS, ContributionRate, Deposit, Depositor,
    Credit, Creditor, DepositRepayment, CreditPayment, PaymentInstalment, ActivityLog,
    RentalPeriod, RentalInstalment,
)

# The Bajaj is rented out for a fixed period at a fixed rate, starting on this
# date. Periods are generated automatically (see ensure_rental_periods_exist).
BAJAJ_RENTAL_START = date(2025, 11, 24)
BAJAJ_RENTAL_INTERVAL_DAYS = 2
BAJAJ_RENTAL_RATE = 15.00

# The schedule is a pure "every other day" cadence with no exceptions —
# confirmed against MRAhmed's own day-count spreadsheet, which counts every
# 2 days from the start date with no slips. (An earlier version of this app
# briefly applied two 1-day drift corrections around 3-14 Jan 2026 to match
# what seemed to be a slip in the payment log; those were removed and the
# affected periods re-dated back onto this pure cadence — see
# _one_time_realign_rental_schedule_to_pure_cadence.)
BAJAJ_RENTAL_DRIFT_DATES = set()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

db_url = os.environ.get("DATABASE_URL", "sqlite:///local.db")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}

db.init_app(app)

login_manager = LoginManager()
login_manager.login_view = "login"
login_manager.init_app(app)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# ---------------------------------------------------------------- auth -----
def role_required(*roles):
    """Restrict a route to users whose role is one of `roles` (admin always allowed)."""
    def decorator(f):
        @wraps(f)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user.role != "admin" and current_user.role not in roles:
                flash("You don't have permission to do that.", "danger")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return wrapped
    return decorator


# Shorthand for routes any logged-in editor (admin or staff) may use.
def editor_required(f):
    return role_required("admin", "staff")(f)


def log_activity(action):
    """Record one audit-trail entry for the signed-in user — just added to the
    session, not committed on its own, so it's saved atomically together with
    whatever change it's describing by that route's own db.session.commit()."""
    db.session.add(ActivityLog(
        user_id=current_user.id if current_user.is_authenticated else None,
        username=current_user.username if current_user.is_authenticated else "system",
        action=action,
    ))


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = User.query.filter_by(username=username).first()
        if user and user.active and user.check_password(password):
            login_user(user)
            if user.must_change_password:
                return redirect(url_for("change_password"))
            nxt = request.args.get("next") or url_for("dashboard")
            return redirect(nxt)
        flash("Incorrect username or password.", "danger")
    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    return redirect(url_for("login"))


@app.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if not current_user.check_password(current):
            flash("Current password is incorrect.", "danger")
        elif len(new) < 8:
            flash("New password must be at least 8 characters.", "danger")
        elif new != confirm:
            flash("New passwords don't match.", "danger")
        else:
            current_user.set_password(new)
            current_user.must_change_password = False
            log_activity("Changed own password")
            db.session.commit()
            flash("Password updated.", "success")
            return redirect(url_for("dashboard"))
    return render_template("change_password.html", forced=current_user.must_change_password)


# ------------------------------------------------------------ user admin ---
@app.route("/users")
@role_required("admin")
def users():
    people = User.query.order_by(User.username).all()
    return render_template("users.html", people=people, roles=ROLES, role_labels=ROLE_LABELS)


@app.route("/activity-log")
@role_required("admin")
def activity_log():
    """Who did what, and when — an append-only audit trail across the whole app."""
    username_filter = request.args.get("username", "").strip()
    q = ActivityLog.query.order_by(ActivityLog.created_at.desc())
    if username_filter:
        q = q.filter(ActivityLog.username == username_filter)
    page = request.args.get("page", 1, type=int)
    per_page = 100
    total = q.count()
    entries = q.offset((page - 1) * per_page).limit(per_page).all()
    usernames = sorted({u for (u,) in db.session.query(ActivityLog.username).distinct().all()})
    return render_template(
        "activity_log.html", entries=entries, usernames=usernames,
        username_filter=username_filter, page=page, per_page=per_page, total=total,
        has_next=(page * per_page) < total, has_prev=page > 1,
    )


@app.route("/users/add", methods=["POST"])
@role_required("admin")
def add_user():
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "viewer")
    if role not in ROLES:
        role = "viewer"
    if not username or len(password) < 8:
        flash("Username is required and password must be at least 8 characters.", "danger")
        return redirect(url_for("users"))
    if User.query.filter_by(username=username).first():
        flash(f"Username '{username}' is already taken.", "danger")
        return redirect(url_for("users"))
    u = User(username=username, role=role, must_change_password=True)
    u.set_password(password)
    db.session.add(u)
    log_activity(f"Created user '{username}' (role: {role})")
    db.session.commit()
    flash(f"Created user '{username}' with role {role}. They'll be asked to change their password on first login.", "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/role", methods=["POST"])
@role_required("admin")
def set_user_role(user_id):
    u = User.query.get_or_404(user_id)
    role = request.form.get("role", u.role)
    if role not in ROLES:
        flash("Invalid role.", "danger")
        return redirect(url_for("users"))
    if u.id == current_user.id and role != "admin":
        flash("You can't remove your own admin privilege.", "danger")
        return redirect(url_for("users"))
    old_role = u.role
    u.role = role
    log_activity(f"Changed {u.username}'s role from {old_role} to {role}")
    db.session.commit()
    flash(f"{u.username}'s role is now {role}.", "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/toggle_active", methods=["POST"])
@role_required("admin")
def toggle_user_active(user_id):
    u = User.query.get_or_404(user_id)
    if u.id == current_user.id:
        flash("You can't deactivate your own account.", "danger")
        return redirect(url_for("users"))
    u.active = not u.active
    log_activity(("Reactivated " if u.active else "Deactivated ") + f"user '{u.username}'")
    db.session.commit()
    flash(("Reactivated " if u.active else "Deactivated ") + u.username, "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/reset_password", methods=["POST"])
@role_required("admin")
def reset_user_password(user_id):
    u = User.query.get_or_404(user_id)
    new_password = request.form.get("password", "")
    if len(new_password) < 8:
        flash("Password must be at least 8 characters.", "danger")
        return redirect(url_for("users"))
    u.set_password(new_password)
    u.must_change_password = True
    log_activity(f"Reset password for user '{u.username}'")
    db.session.commit()
    flash(f"Password reset for {u.username}. They'll be asked to change it on next login.", "success")
    return redirect(url_for("users"))


@app.route("/users/<int:user_id>/delete", methods=["POST"])
@role_required("admin")
def delete_user(user_id):
    u = User.query.get_or_404(user_id)
    if u.id == current_user.id:
        flash("You can't delete your own account.", "danger")
        return redirect(url_for("users"))
    name = u.username
    db.session.delete(u)
    log_activity(f"Deleted user '{name}'")
    db.session.commit()
    flash(f"Deleted user '{name}'.", "success")
    return redirect(url_for("users"))


# ------------------------------------------------------------- helpers -----
def get_or_create_payment(contributor, year, month):
    """Returns the Payment row for this contributor/period, creating it if needed.
    Returns None for a period before the contributor's start date — no obligation existed yet."""
    p = contributor.payment_for(year, month)
    if not p:
        if contributor.joined_on:
            start_key = contributor.joined_on.year * 12 + contributor.joined_on.month
            if year * 12 + month < start_key:
                return None
        p = Payment(
            contributor_id=contributor.id,
            year=year,
            month=month,
            amount=contributor.rate_on(year, month),
            paid=False,
        )
        db.session.add(p)
        db.session.commit()
    return p


def ensure_payments_exist(year):
    """Make sure every active contributor has a payment row for every month of `year`."""
    changed = False
    contributors = Contributor.query.filter_by(active=True).all()
    for c in contributors:
        start_key = (c.joined_on.year * 12 + c.joined_on.month) if c.joined_on else 0
        for m in range(1, 13):
            if year * 12 + m < start_key:
                continue  # don't create an obligation before they joined
            if not c.payment_for(year, m):
                db.session.add(Payment(
                    contributor_id=c.id, year=year, month=m,
                    amount=c.rate_on(year, m), paid=False,
                ))
                changed = True
    if changed:
        db.session.commit()


def ensure_rental_periods_exist(through=None):
    """Make sure a RentalPeriod row exists for every 2-day stretch (see
    BAJAJ_RENTAL_DRIFT_DATES — empty under the current, confirmed-pure
    schedule) from the Bajaj's rental start date up to (and including the one
    covering) `through` (today, by default). Safe to call repeatedly — only
    ever adds rows that don't exist yet, so it keeps the schedule topped up
    as real time passes."""
    through = through or date.today()
    existing_starts = {p.period_start for p in RentalPeriod.query.all()}
    starts = []
    d = BAJAJ_RENTAL_START
    while d <= through:
        starts.append(d)
        step = 1 if d in BAJAJ_RENTAL_DRIFT_DATES else BAJAJ_RENTAL_INTERVAL_DAYS
        d += timedelta(days=step)
    changed = False
    for i, s in enumerate(starts):
        if s in existing_starts:
            continue
        end = (starts[i + 1] - timedelta(days=1)) if i + 1 < len(starts) \
            else s + timedelta(days=BAJAJ_RENTAL_INTERVAL_DAYS - 1)
        db.session.add(RentalPeriod(period_start=s, period_end=end, amount=BAJAJ_RENTAL_RATE))
        changed = True
    if changed:
        db.session.commit()


def available_years():
    """Every year selectable for Mark Paid / Dashboard / Reports — not just years
    that already have a Payment row. A year with no rows yet simply has none
    created until it's visited (ensure_payments_exist creates them lazily), so
    without this a year nobody has opened yet (e.g. a contributor's actual start
    year) could never be reached at all."""
    years = set(r[0] for r in db.session.query(Payment.year).distinct())
    earliest_join = db.session.query(db.func.min(Contributor.joined_on)).scalar()
    earliest_rate = db.session.query(db.func.min(ContributionRate.effective_from)).scalar()
    candidates = [y for y in (
        earliest_join.year if earliest_join else None,
        earliest_rate.year if earliest_rate else None,
    ) if y is not None]
    start_year = min(candidates) if candidates else date.today().year
    # +2 (not +1) so next year is already selectable near year-end, before anyone
    # has marked a payment in it yet — otherwise December 2026 could never reach
    # 2027 since range()'s upper bound is exclusive.
    years.update(range(start_year, date.today().year + 2))
    years.add(date.today().year)
    years.add(date.today().year + 1)
    return sorted(years, reverse=True)


# ---------------------------------------------------------- xlsx export ----
def build_xlsx(sheets, filename):
    """sheets: list of (sheet_name, headers, rows) where rows is a list of lists."""
    wb = Workbook()
    wb.remove(wb.active)
    for name, headers, data_rows in sheets:
        ws = wb.create_sheet(title=name[:31])
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for row in data_rows:
            ws.append(row)
        for col in ws.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(max(width + 2, 10), 40)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf, as_attachment=True, download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# -------------------------------------------------------------- views ------
@app.route("/")
@login_required
def dashboard():
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)
    if month < 1 or month > 12:
        month = today.month
    ensure_payments_exist(year)

    contributors = Contributor.query.filter_by(active=True).order_by(Contributor.name).all()
    rows = []
    expected_total = 0.0
    collected_total = 0.0
    for c in contributors:
        not_yet_joined = bool(c.joined_on) and (year * 12 + month) < (c.joined_on.year * 12 + c.joined_on.month)
        p = c.payment_for(year, month)
        due = float(p.amount) if p else c.rate_on(year, month)
        status = p.status if p else "unpaid"
        if not not_yet_joined:
            expected_total += due
            if p:
                collected_total += p.total_paid
        rows.append({
            "contributor": c, "payment": p, "due": due, "status": status,
            "paid": status == "paid", "not_yet_joined": not_yet_joined,
        })

    year_expected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
        .filter(Payment.year == year).scalar() or 0
    year_collected = sum(p.total_paid for p in Payment.query.filter_by(year=year).all())
    year_expenses = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)) \
        .filter(extract("year", Expense.date) == year).scalar() or 0

    year_assets = db.session.query(db.func.coalesce(db.func.sum(FixedAsset.cost), 0)) \
        .filter(extract("year", FixedAsset.purchase_date) == year).scalar() or 0

    # The real cash-in-hand figure, not just this year's collected-expenses-assets —
    # it's the exact same number the Cash Account shows as its closing balance for
    # `year` (same ledger, same function), so the two pages can never disagree.
    cash_balance = cash_balance_as_of_year_end(year)

    recent_expenses = Expense.query.order_by(Expense.date.desc(), Expense.id.desc()).limit(5).all()

    return render_template(
        "dashboard.html",
        rows=rows, year=year, month=month, month_name=MONTH_NAMES[month - 1],
        years=available_years(), month_names=MONTH_NAMES,
        today_year=today.year, today_month=today.month,
        expected_total=expected_total, collected_total=collected_total,
        year_expected=float(year_expected), year_collected=float(year_collected),
        year_expenses=float(year_expenses), year_assets=float(year_assets),
        cash_balance=cash_balance,
        recent_expenses=recent_expenses,
        contributor_count=len(contributors),
    )


def _parse_date(value, default=None):
    if not value:
        return default
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return default


@app.route("/payments/<int:contributor_id>/<int:year>/<int:month>/mark-paid", methods=["POST"])
@editor_required
def mark_payment_paid(contributor_id, year, month):
    """Quick one-click 'mark fully paid' — records a single instalment for
    whatever is still outstanding on this month's due, dated today by default
    (or a backdated date from the form)."""
    c = Contributor.query.get_or_404(contributor_id)
    next_url = request.form.get("next") or url_for("payments", year=year, month=month)
    p = get_or_create_payment(c, year, month)
    if p is None:
        flash(f"{c.name} hadn't joined yet in {MONTH_NAMES[month-1]} {year}.", "danger")
        return redirect(next_url)
    if p.outstanding_amount <= 0.0001:
        flash(f"{c.name} is already fully paid for {MONTH_NAMES[month-1]} {year}.", "info")
        return redirect(next_url)
    d = _parse_date(request.form.get("paid_on"), default=date.today())
    amt = p.outstanding_amount
    db.session.add(PaymentInstalment(payment_id=p.id, amount=amt, paid_date=d))
    log_activity(f"Marked {c.name} paid in full for {MONTH_NAMES[month-1]} {year} (${amt:.2f})")
    db.session.commit()
    flash(f"Marked {c.name} as paid in full for {MONTH_NAMES[month-1]} {year}.", "success")
    return redirect(next_url)


@app.route("/payments/<int:contributor_id>/<int:year>/<int:month>/instalments/add", methods=["POST"])
@editor_required
def add_payment_instalment(contributor_id, year, month):
    """Record a partial (or full, custom-amount) payment toward this month's due."""
    c = Contributor.query.get_or_404(contributor_id)
    next_url = request.form.get("next") or url_for("payments", year=year, month=month)
    p = get_or_create_payment(c, year, month)
    if p is None:
        flash(f"{c.name} hadn't joined yet in {MONTH_NAMES[month-1]} {year}.", "danger")
        return redirect(next_url)
    amount = request.form.get("amount", "0").strip() or "0"
    amount = float(amount)
    if amount <= 0:
        flash("Payment amount must be greater than zero.", "danger")
        return redirect(next_url)
    if amount > p.outstanding_amount + 0.01:
        flash(f"That's more than the ${p.outstanding_amount:.2f} still outstanding for "
              f"{c.name} in {MONTH_NAMES[month-1]} {year}.", "danger")
        return redirect(next_url)
    d = _parse_date(request.form.get("paid_on"), default=date.today())
    note = request.form.get("note", "").strip()
    db.session.add(PaymentInstalment(payment_id=p.id, amount=amount, paid_date=d, note=note))
    log_activity(f"Recorded a partial payment of ${amount:.2f} from {c.name} for {MONTH_NAMES[month-1]} {year}")
    db.session.commit()
    flash(f"Recorded ${amount:.2f} from {c.name} for {MONTH_NAMES[month-1]} {year}.", "success")
    return redirect(next_url)


@app.route("/payments/instalments/<int:instalment_id>/delete", methods=["POST"])
@editor_required
def delete_payment_instalment(instalment_id):
    i = PaymentInstalment.query.get_or_404(instalment_id)
    next_url = request.form.get("next") or url_for("payments")
    p = i.payment
    log_activity(f"Removed a ${float(i.amount):.2f} instalment from {p.contributor.name}'s "
                 f"{MONTH_NAMES[p.month-1]} {p.year} payment")
    db.session.delete(i)
    db.session.commit()
    flash("Payment instalment removed.", "success")
    return redirect(next_url)


@app.route("/payments")
@login_required
def payments():
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)
    ensure_payments_exist(year)

    contributors = Contributor.query.filter_by(active=True).order_by(Contributor.name).all()
    rows = []
    for c in contributors:
        p = get_or_create_payment(c, year, month)
        rows.append({"contributor": c, "payment": p, "not_yet_joined": p is None})

    return render_template(
        "payments.html", rows=rows, year=year, month=month,
        month_name=MONTH_NAMES[month - 1], years=available_years(), months=list(enumerate(MONTH_NAMES, start=1)),
        today_iso=today.isoformat(),
    )


@app.route("/contributors")
@login_required
def contributors():
    people = Contributor.query.order_by(Contributor.active.desc(), Contributor.name).all()
    return render_template(
        "contributors.html", people=people,
        today_iso=date.today().isoformat(), today_date=date.today(),
    )


@app.route("/contributors/add", methods=["POST"])
@editor_required
def add_contributor():
    name = request.form.get("name", "").strip()
    amount = request.form.get("monthly_amount", "0").strip() or "0"
    phone = request.form.get("phone", "").strip()
    notes = request.form.get("notes", "").strip()
    joined_on = _parse_date(request.form.get("joined_on"), default=date.today())
    if not name:
        flash("Name is required.", "danger")
        return redirect(url_for("contributors"))
    c = Contributor(name=name, monthly_amount=float(amount), phone=phone, notes=notes, joined_on=joined_on)
    db.session.add(c)
    db.session.flush()
    db.session.add(ContributionRate(
        contributor_id=c.id, amount=float(amount),
        effective_from=joined_on,
        note="Initial rate",
    ))
    log_activity(f"Added contributor '{name}' (${float(amount):.2f}/month)")
    db.session.commit()

    # backfill payment rows for the current year so they show immediately
    ensure_payments_exist(date.today().year)
    flash(f"Added {name}.", "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/edit", methods=["POST"])
@editor_required
def edit_contributor(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    old_name = c.name
    c.name = request.form.get("name", c.name).strip()
    c.phone = request.form.get("phone", "").strip()
    c.notes = request.form.get("notes", "").strip()
    log_activity(f"Edited contributor profile: {old_name}" +
                 (f" (renamed to {c.name})" if c.name != old_name else ""))
    db.session.commit()
    flash(f"Updated {c.name}.", "success")
    return redirect(url_for("contributors"))


def _recalc_unpaid_payments(c):
    """After a rate change, recompute amounts for payment rows that aren't paid yet
    (not even partially — otherwise a partial instalment already on record could
    end up exceeding the newly recalculated amount)."""
    for p in c.payments:
        if p.total_paid <= 0.0001:
            p.amount = c.rate_on(p.year, p.month)


@app.route("/contributors/<int:contributor_id>/rate", methods=["POST"])
@editor_required
def change_contributor_rate(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    amount = request.form.get("amount", "").strip()
    effective_from = _parse_date(request.form.get("effective_from"))
    note = request.form.get("note", "").strip()
    if not amount or not effective_from:
        flash("Enter the new amount and the date the new rate starts.", "danger")
        return redirect(url_for("contributors"))
    db.session.add(ContributionRate(
        contributor_id=c.id, amount=float(amount),
        effective_from=effective_from, note=note,
    ))
    log_activity(f"Changed {c.name}'s rate to ${float(amount):.2f}/month "
                 f"(effective {effective_from.strftime('%d %b %Y')})")
    db.session.commit()
    # keep the headline monthly_amount in step with whatever rate is current today
    c.monthly_amount = c.current_rate
    _recalc_unpaid_payments(c)
    db.session.commit()
    flash(f"{c.name}'s rate is now ${float(amount):.2f}, effective {effective_from.strftime('%d %b %Y')}.", "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/rate/<int:rate_id>/delete", methods=["POST"])
@editor_required
def delete_contributor_rate(contributor_id, rate_id):
    c = Contributor.query.get_or_404(contributor_id)
    r = ContributionRate.query.filter_by(id=rate_id, contributor_id=c.id).first_or_404()
    if c.rates.count() <= 1:
        flash("A contributor needs at least one rate on record.", "danger")
        return redirect(url_for("contributors"))
    log_activity(f"Removed a ${float(r.amount):.2f} rate entry (from "
                 f"{r.effective_from.strftime('%d %b %Y')}) for {c.name}")
    db.session.delete(r)
    db.session.commit()
    c.monthly_amount = c.current_rate
    _recalc_unpaid_payments(c)
    db.session.commit()
    flash("Rate entry removed.", "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/toggle_active", methods=["POST"])
@editor_required
def toggle_contributor_active(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    c.active = not c.active
    log_activity(("Reactivated " if c.active else "Deactivated ") + f"contributor {c.name}")
    db.session.commit()
    flash(("Reactivated " if c.active else "Made inactive: ") + c.name, "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/delete", methods=["POST"])
@editor_required
def delete_contributor(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    name = c.name
    log_activity(f"Deleted contributor '{name}' and all their payment records")
    db.session.delete(c)
    db.session.commit()
    flash(f"Deleted {name} and all their payment records.", "success")
    return redirect(url_for("contributors"))


def compute_statement(contributor_id, year):
    c = Contributor.query.get_or_404(contributor_id)
    ensure_payments_exist(year)

    start_key = (c.joined_on.year * 12 + c.joined_on.month) if c.joined_on else 0
    rows = []
    for m in range(1, 13):
        not_yet_joined = (year * 12 + m) < start_key
        p = c.payment_for(year, m)
        status = (p.status if p else "unpaid") if not not_yet_joined else "unpaid"
        rows.append({
            "month": m, "month_name": MONTH_NAMES[m - 1],
            "payment": p,
            "due": 0.0 if not_yet_joined else (float(p.amount) if p else c.rate_on(year, m)),
            "paid_amount": p.total_paid if p else 0.0,
            "status": status,
            "paid": status == "paid",
            "paid_on": p.last_paid_on if p else None,
            "not_yet_joined": not_yet_joined,
        })

    total_due = sum(r["due"] for r in rows)
    total_paid = sum(r["paid_amount"] for r in rows)
    total_outstanding = total_due - total_paid

    return {
        "c": c, "rows": rows,
        "total_due": total_due, "total_paid": total_paid, "total_outstanding": total_outstanding,
        "lifetime_paid": c.total_paid(), "lifetime_due": c.total_expected(),
    }


@app.route("/statement/<int:contributor_id>")
@login_required
def statement(contributor_id):
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    ctx = compute_statement(contributor_id, year)
    return render_template(
        "statement.html", year=year, years=available_years(), today_iso=today.isoformat(), **ctx
    )


@app.route("/statement/<int:contributor_id>/export.xlsx")
@login_required
def export_statement_xlsx(contributor_id):
    year = request.args.get("year", date.today().year, type=int)
    ctx = compute_statement(contributor_id, year)
    status_labels = {"unpaid": "Unpaid", "partial": "Partially paid", "paid": "Paid"}
    rows = [[r["month_name"], r["due"], r["paid_amount"], r["due"] - r["paid_amount"],
             status_labels[r["status"]], r["paid_on"].isoformat() if r["paid_on"] else ""]
            for r in ctx["rows"]]
    rows.append(["Total", ctx["total_due"], ctx["total_paid"], ctx["total_outstanding"], "", ""])
    return build_xlsx(
        [(f"{ctx['c'].name} {year}", ["Month", "Due", "Paid", "Outstanding", "Status", "Last paid on"], rows)],
        f"statement_{ctx['c'].name.replace(' ', '_')}_{year}.xlsx",
    )


@app.route("/expenses", methods=["GET"])
@login_required
def expenses():
    today = date.today()
    year = request.args.get("year", "all")
    q = Expense.query
    if year != "all":
        q = q.filter(extract("year", Expense.date) == int(year))
    items = q.order_by(Expense.date.desc(), Expense.id.desc()).all()
    total = sum(float(e.amount) for e in items)

    years = sorted({e.date.year for e in Expense.query.all()} | {today.year}, reverse=True)
    categories = sorted({e.category for e in Expense.query.all() if e.category} | {"General"})

    return render_template(
        "expenses.html", items=items, total=total, year=year, years=years,
        categories=categories, today=today,
    )


@app.route("/expenses/export.xlsx")
@login_required
def export_expenses_xlsx():
    year = request.args.get("year", "all")
    q = Expense.query
    if year != "all":
        q = q.filter(extract("year", Expense.date) == int(year))
    items = q.order_by(Expense.date.desc(), Expense.id.desc()).all()
    rows = [[e.date.isoformat(), e.description, e.category, float(e.amount)] for e in items]
    rows.append(["", "", "Total", sum(float(e.amount) for e in items)])
    suffix = "all_time" if year == "all" else str(year)
    return build_xlsx(
        [("Expenses", ["Date", "Description", "Category", "Amount"], rows)],
        f"expenses_{suffix}.xlsx",
    )


@app.route("/expenses/add", methods=["POST"])
@editor_required
def add_expense():
    try:
        d = datetime.strptime(request.form.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    description = request.form.get("description", "").strip()
    category = request.form.get("category", "").strip() or "General"
    amount = request.form.get("amount", "0").strip() or "0"
    if not description:
        flash("Description is required.", "danger")
        return redirect(url_for("expenses"))
    e = Expense(date=d, description=description, category=category, amount=float(amount))
    db.session.add(e)
    log_activity(f"Added expense: {description} — ${float(amount):.2f} ({category})")
    db.session.commit()
    flash("Expense added.", "success")
    return redirect(url_for("expenses"))


@app.route("/expenses/<int:expense_id>/edit", methods=["POST"])
@editor_required
def edit_expense(expense_id):
    e = Expense.query.get_or_404(expense_id)
    description = request.form.get("description", "").strip()
    if not description:
        flash("Description is required.", "danger")
        return redirect(url_for("expenses"))
    e.date = _parse_date(request.form.get("date"), default=e.date)
    e.description = description
    e.category = request.form.get("category", "").strip() or e.category
    amount = request.form.get("amount", "").strip()
    if amount:
        e.amount = float(amount)
    log_activity(f"Edited expense: {e.description} — ${float(e.amount):.2f}")
    db.session.commit()
    flash("Expense updated.", "success")
    return redirect(url_for("expenses"))


@app.route("/expenses/<int:expense_id>/delete", methods=["POST"])
@editor_required
def delete_expense(expense_id):
    e = Expense.query.get_or_404(expense_id)
    log_activity(f"Deleted expense: {e.description} — ${float(e.amount):.2f}")
    db.session.delete(e)
    db.session.commit()
    flash("Expense deleted.", "success")
    return redirect(url_for("expenses"))


@app.route("/deposits", methods=["GET"])
@login_required
def deposits():
    today = date.today()
    status = request.args.get("status", "all")  # all | outstanding | partial | repaid
    items = Deposit.query.order_by(Deposit.deposit_date.desc(), Deposit.id.desc()).all()
    if status in ("outstanding", "partial", "repaid"):
        items = [d for d in items if d.status == status]

    all_deposits = Deposit.query.all()
    total_deposited = sum(float(d.amount) for d in all_deposits)
    total_repaid_amt = sum(d.total_repaid for d in all_deposits)
    total_outstanding = total_deposited - total_repaid_amt

    depositors = Depositor.query.order_by(Depositor.name).all()
    active_depositors = [p for p in depositors if p.active]

    return render_template(
        "deposits.html", items=items, status=status, today=today,
        total_deposited=total_deposited, total_outstanding=total_outstanding,
        total_repaid=total_repaid_amt, depositors=depositors, active_depositors=active_depositors,
    )


@app.route("/deposits/export.xlsx")
@login_required
def export_deposits_xlsx():
    status = request.args.get("status", "all")
    items = Deposit.query.order_by(Deposit.deposit_date.desc(), Deposit.id.desc()).all()
    if status in ("outstanding", "partial", "repaid"):
        items = [d for d in items if d.status == status]
    status_labels = {"outstanding": "Outstanding", "partial": "Partially repaid", "repaid": "Repaid"}
    rows = [
        [d.deposit_date.isoformat(), d.depositor.name, float(d.amount), d.note or "",
         status_labels[d.status], d.total_repaid, d.outstanding_amount]
        for d in items
    ]
    rows.append(["", "Total", sum(float(d.amount) for d in items), "", "",
                 sum(d.total_repaid for d in items), sum(d.outstanding_amount for d in items)])
    return build_xlsx(
        [("Deposits", ["Date", "Depositor", "Amount", "Note", "Status", "Repaid so far", "Outstanding"], rows)],
        f"deposits_{status}.xlsx",
    )


@app.route("/depositors/add", methods=["POST"])
@editor_required
def add_depositor():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Depositor name is required.", "danger")
        return redirect(url_for("deposits"))
    db.session.add(Depositor(name=name))
    log_activity(f"Added depositor '{name}'")
    db.session.commit()
    flash(f"Added depositor: {name}.", "success")
    return redirect(url_for("deposits"))


@app.route("/depositors/<int:depositor_id>/edit", methods=["POST"])
@editor_required
def edit_depositor(depositor_id):
    p = Depositor.query.get_or_404(depositor_id)
    name = request.form.get("name", "").strip()
    if not name:
        flash("Depositor name is required.", "danger")
        return redirect(url_for("deposits"))
    p.name = name
    p.active = request.form.get("active") == "on"
    log_activity(f"Updated depositor '{p.name}'")
    db.session.commit()
    flash(f"Updated depositor: {p.name}.", "success")
    return redirect(url_for("deposits"))


@app.route("/depositors/<int:depositor_id>/delete", methods=["POST"])
@editor_required
def delete_depositor(depositor_id):
    p = Depositor.query.get_or_404(depositor_id)
    if p.deposits.count():
        flash(f"Can't delete {p.name} — they have deposit entries on record. "
              "Mark them inactive instead.", "danger")
        return redirect(url_for("deposits"))
    log_activity(f"Deleted depositor '{p.name}'")
    db.session.delete(p)
    db.session.commit()
    flash(f"Deleted depositor: {p.name}.", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/add", methods=["POST"])
@editor_required
def add_deposit():
    depositor_id = request.form.get("depositor_id", type=int)
    depositor = Depositor.query.get(depositor_id) if depositor_id else None
    if not depositor:
        flash("Please select a depositor.", "danger")
        return redirect(url_for("deposits"))
    try:
        d = datetime.strptime(request.form.get("deposit_date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    amount = request.form.get("amount", "0").strip() or "0"
    if float(amount) <= 0:
        flash("Deposit amount must be greater than zero.", "danger")
        return redirect(url_for("deposits"))
    note = request.form.get("note", "").strip()
    dep = Deposit(depositor_id=depositor.id, amount=float(amount), deposit_date=d, note=note)
    db.session.add(dep)
    log_activity(f"Recorded a deposit of ${float(amount):.2f} from {depositor.name}")
    db.session.commit()
    flash(f"Deposit of ${float(amount):.2f} from {depositor.name} recorded.", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/<int:deposit_id>/edit", methods=["POST"])
@editor_required
def edit_deposit(deposit_id):
    dep = Deposit.query.get_or_404(deposit_id)
    depositor_id = request.form.get("depositor_id", type=int)
    if depositor_id:
        dep.depositor_id = depositor_id
    dep.deposit_date = _parse_date(request.form.get("deposit_date"), default=dep.deposit_date)
    amount = request.form.get("amount", "").strip()
    if amount:
        dep.amount = float(amount)
    dep.note = request.form.get("note", "").strip()
    log_activity(f"Edited a deposit from {dep.depositor.name} (${float(dep.amount):.2f})")
    db.session.commit()
    flash("Deposit updated.", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/<int:deposit_id>/repayments/add", methods=["POST"])
@editor_required
def add_deposit_repayment(deposit_id):
    dep = Deposit.query.get_or_404(deposit_id)
    amount = request.form.get("amount", "0").strip() or "0"
    amount = float(amount)
    if amount <= 0:
        flash("Repayment amount must be greater than zero.", "danger")
        return redirect(url_for("deposits"))
    if amount > dep.outstanding_amount + 0.01:
        flash(f"That's more than the ${dep.outstanding_amount:.2f} still outstanding on this deposit.", "danger")
        return redirect(url_for("deposits"))
    d = _parse_date(request.form.get("paid_date"), default=date.today())
    note = request.form.get("note", "").strip()
    db.session.add(DepositRepayment(deposit_id=dep.id, amount=amount, paid_date=d, note=note))
    log_activity(f"Repaid ${amount:.2f} of the deposit from {dep.depositor.name}")
    db.session.commit()
    flash(f"Recorded ${amount:.2f} repaid by {dep.depositor.name}.", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/repayments/<int:repayment_id>/delete", methods=["POST"])
@editor_required
def delete_deposit_repayment(repayment_id):
    r = DepositRepayment.query.get_or_404(repayment_id)
    log_activity(f"Removed a ${float(r.amount):.2f} deposit-repayment instalment "
                 f"for {r.deposit.depositor.name}")
    db.session.delete(r)
    db.session.commit()
    flash("Repayment instalment removed.", "success")
    return redirect(url_for("deposits"))


@app.route("/deposits/<int:deposit_id>/delete", methods=["POST"])
@editor_required
def delete_deposit(deposit_id):
    dep = Deposit.query.get_or_404(deposit_id)
    log_activity(f"Deleted a ${float(dep.amount):.2f} deposit from {dep.depositor.name} "
                 "and all its repayment instalments")
    db.session.delete(dep)
    db.session.commit()
    flash("Deposit entry deleted.", "success")
    return redirect(url_for("deposits"))


@app.route("/creditors", methods=["GET"])
@login_required
def creditors_page():
    """The Loan Account: short-term, interest-free loans the collection gives OUT to
    someone (a borrower), to be repaid later. Internally this still uses the
    Creditor/Credit/CreditPayment models and routes from before the rename, but the
    cash flow is the reverse of a Deposit: giving the loan is cash out, and getting
    it repaid back is cash in (see compute_cash_account)."""
    today = date.today()
    status = request.args.get("status", "all")  # all | outstanding | partial | paid
    items = Credit.query.order_by(Credit.credit_date.desc(), Credit.id.desc()).all()
    if status in ("outstanding", "partial", "paid"):
        items = [c for c in items if c.status == status]

    all_credits = Credit.query.all()
    total_loaned = sum(float(c.amount) for c in all_credits)
    total_paid_amt = sum(c.total_paid for c in all_credits)
    total_outstanding = total_loaned - total_paid_amt

    creditors = Creditor.query.order_by(Creditor.name).all()
    active_creditors = [p for p in creditors if p.active]

    return render_template(
        "creditors.html", items=items, status=status, today=today,
        total_loaned=total_loaned, total_outstanding=total_outstanding,
        total_paid=total_paid_amt, creditors=creditors, active_creditors=active_creditors,
    )


@app.route("/credits/export.xlsx")
@login_required
def export_credits_xlsx():
    status = request.args.get("status", "all")
    items = Credit.query.order_by(Credit.credit_date.desc(), Credit.id.desc()).all()
    if status in ("outstanding", "partial", "paid"):
        items = [c for c in items if c.status == status]
    status_labels = {"outstanding": "Outstanding", "partial": "Partially repaid", "paid": "Repaid"}
    rows = [
        [c.credit_date.isoformat(), c.creditor.name, float(c.amount), c.note or "",
         status_labels[c.status], c.total_paid, c.outstanding_amount]
        for c in items
    ]
    rows.append(["", "Total", sum(float(c.amount) for c in items), "", "",
                 sum(c.total_paid for c in items), sum(c.outstanding_amount for c in items)])
    return build_xlsx(
        [("Loans", ["Date", "Borrower", "Amount", "Note", "Status", "Repaid so far", "Outstanding"], rows)],
        f"loans_{status}.xlsx",
    )


@app.route("/creditors/add", methods=["POST"])
@editor_required
def add_creditor():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Borrower name is required.", "danger")
        return redirect(url_for("creditors_page"))
    db.session.add(Creditor(name=name, is_bajaj=request.form.get("is_bajaj") == "on"))
    log_activity(f"Added borrower '{name}'")
    db.session.commit()
    flash(f"Added borrower: {name}.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/creditors/<int:creditor_id>/edit", methods=["POST"])
@editor_required
def edit_creditor(creditor_id):
    p = Creditor.query.get_or_404(creditor_id)
    name = request.form.get("name", "").strip()
    if not name:
        flash("Borrower name is required.", "danger")
        return redirect(url_for("creditors_page"))
    p.name = name
    p.active = request.form.get("active") == "on"
    p.is_bajaj = request.form.get("is_bajaj") == "on"
    log_activity(f"Updated borrower '{p.name}'")
    db.session.commit()
    flash(f"Updated borrower: {p.name}.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/creditors/<int:creditor_id>/delete", methods=["POST"])
@editor_required
def delete_creditor(creditor_id):
    p = Creditor.query.get_or_404(creditor_id)
    if p.credits.count():
        flash(f"Can't delete {p.name} — they have loan entries on record. "
              "Mark them inactive instead.", "danger")
        return redirect(url_for("creditors_page"))
    log_activity(f"Deleted borrower '{p.name}'")
    db.session.delete(p)
    db.session.commit()
    flash(f"Deleted borrower: {p.name}.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/credits/add", methods=["POST"])
@editor_required
def add_credit():
    creditor_id = request.form.get("creditor_id", type=int)
    creditor = Creditor.query.get(creditor_id) if creditor_id else None
    if not creditor:
        flash("Please select a borrower.", "danger")
        return redirect(url_for("creditors_page"))
    try:
        d = datetime.strptime(request.form.get("credit_date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    amount = request.form.get("amount", "0").strip() or "0"
    if float(amount) <= 0:
        flash("Amount must be greater than zero.", "danger")
        return redirect(url_for("creditors_page"))
    note = request.form.get("note", "").strip()
    cr = Credit(creditor_id=creditor.id, amount=float(amount), credit_date=d, note=note)
    db.session.add(cr)
    log_activity(f"Recorded a loan of ${float(amount):.2f} to {creditor.name}")
    db.session.commit()
    flash(f"Recorded ${float(amount):.2f} loaned out to {creditor.name}.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/credits/<int:credit_id>/edit", methods=["POST"])
@editor_required
def edit_credit(credit_id):
    cr = Credit.query.get_or_404(credit_id)
    creditor_id = request.form.get("creditor_id", type=int)
    if creditor_id:
        cr.creditor_id = creditor_id
    cr.credit_date = _parse_date(request.form.get("credit_date"), default=cr.credit_date)
    amount = request.form.get("amount", "").strip()
    if amount:
        cr.amount = float(amount)
    cr.note = request.form.get("note", "").strip()
    log_activity(f"Edited a loan to {cr.creditor.name} (${float(cr.amount):.2f})")
    db.session.commit()
    flash("Loan entry updated.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/credits/<int:credit_id>/payments/add", methods=["POST"])
@editor_required
def add_credit_payment(credit_id):
    cr = Credit.query.get_or_404(credit_id)
    next_url = request.form.get("next") or url_for("creditors_page")
    amount = request.form.get("amount", "0").strip() or "0"
    amount = float(amount)
    if amount <= 0:
        flash("Repayment amount must be greater than zero.", "danger")
        return redirect(next_url)
    if amount > cr.outstanding_amount + 0.01:
        flash(f"That's more than the ${cr.outstanding_amount:.2f} still outstanding on this loan.", "danger")
        return redirect(next_url)
    d = _parse_date(request.form.get("paid_date"), default=date.today())
    note = request.form.get("note", "").strip()
    db.session.add(CreditPayment(credit_id=cr.id, amount=amount, paid_date=d, note=note))
    log_activity(f"Recorded a loan repayment of ${amount:.2f} from {cr.creditor.name}")
    db.session.commit()
    flash(f"Recorded ${amount:.2f} repaid by {cr.creditor.name}.", "success")
    return redirect(next_url)


@app.route("/credits/payments/<int:payment_id>/delete", methods=["POST"])
@editor_required
def delete_credit_payment(payment_id):
    p = CreditPayment.query.get_or_404(payment_id)
    log_activity(f"Removed a ${float(p.amount):.2f} loan-repayment instalment "
                 f"for {p.credit.creditor.name}")
    db.session.delete(p)
    db.session.commit()
    flash("Repayment instalment removed.", "success")
    return redirect(url_for("creditors_page"))


@app.route("/credits/<int:credit_id>/delete", methods=["POST"])
@editor_required
def delete_credit(credit_id):
    cr = Credit.query.get_or_404(credit_id)
    log_activity(f"Deleted a ${float(cr.amount):.2f} loan to {cr.creditor.name} "
                 "and all its repayment instalments")
    db.session.delete(cr)
    db.session.commit()
    flash("Loan entry deleted.", "success")
    return redirect(url_for("creditors_page"))


def compute_reports(year, month):
    ensure_payments_exist(year)

    # Monthly breakdown for the year
    monthly = []
    for m in range(1, 13):
        expected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
            .filter(Payment.year == year, Payment.month == m).scalar() or 0
        collected = sum(p.total_paid for p in Payment.query.filter_by(year=year, month=m).all())
        exp = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)) \
            .filter(extract("year", Expense.date) == year, extract("month", Expense.date) == m).scalar() or 0
        monthly.append({
            "month": m, "month_name": MONTH_NAMES[m - 1],
            "expected": float(expected), "collected": float(collected),
            "outstanding": float(expected) - float(collected),
            "expenses": float(exp),
            "net": float(collected) - float(exp),
        })

    year_expected = sum(r["expected"] for r in monthly)
    year_collected = sum(r["collected"] for r in monthly)
    year_expenses = sum(r["expenses"] for r in monthly)
    # Sum of the monthly table's own "Net" column (collected − expenses, per month) —
    # used only as that table's Total row, so the Total agrees with the rows above it.
    monthly_net_total = sum(r["net"] for r in monthly)

    # The real cash-in-hand figure for this year — same ledger as the Cash Account
    # and the Dashboard, so this page's headline always agrees with theirs too.
    year_net = cash_balance_as_of_year_end(year)

    # Per-contributor breakdown, optionally for a single month
    contributors = Contributor.query.order_by(Contributor.name).all()
    per_contributor = []
    for c in contributors:
        if month:
            p = c.payment_for(year, month)
            if p is None:
                # No payment record was ever created for this exact period — they weren't
                # a contributor yet then (ensure_payments_exist skips periods before joining).
                continue
            due = float(p.amount)
            paid_amt = p.total_paid
            status_label = {"paid": "Paid", "partial": "Partial", "unpaid": "Unpaid"}[p.status]
            per_contributor.append({"name": c.name, "due": due, "paid_amount": paid_amt,
                                     "outstanding": due - paid_amt, "status": status_label})
        else:
            if c.payments.filter_by(year=year).count() == 0:
                # Never had any payment obligation in this year — wasn't part of the group yet.
                continue
            due = c.total_expected(year)
            paid_amt = c.total_paid(year)
            per_contributor.append({"name": c.name, "due": due, "paid_amount": paid_amt,
                                     "outstanding": due - paid_amt,
                                     "status": "Paid up" if due - paid_amt <= 0.0001 else "Outstanding"})

    return {
        "monthly": monthly, "year_expected": year_expected, "year_collected": year_collected,
        "year_expenses": year_expenses, "year_net": year_net, "monthly_net_total": monthly_net_total,
        "per_contributor": per_contributor,
    }


@app.route("/reports")
@login_required
def reports():
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", type=int)  # optional
    ctx = compute_reports(year, month)
    return render_template(
        "reports.html", year=year, month=month, years=available_years(),
        months=list(enumerate(MONTH_NAMES, start=1)), **ctx
    )


@app.route("/reports/export.xlsx")
@login_required
def export_reports_xlsx():
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", type=int)
    ctx = compute_reports(year, month)

    monthly_rows = [[r["month_name"], r["expected"], r["collected"], r["outstanding"], r["expenses"], r["net"]]
                     for r in ctx["monthly"]]
    monthly_rows.append(["Total", ctx["year_expected"], ctx["year_collected"], None, ctx["year_expenses"], ctx["monthly_net_total"]])
    monthly_rows.append(["Cash balance (Cash Account)", None, None, None, None, ctx["year_net"]])

    per_contrib_rows = [[r["name"], r["due"], r["paid_amount"], r["outstanding"], r["status"]]
                         for r in ctx["per_contributor"]]

    suffix = f"{year}" + (f"_{MONTH_NAMES[month-1]}" if month else "")
    return build_xlsx(
        [
            (f"Monthly {year}", ["Month", "Expected", "Collected", "Outstanding", "Expenses", "Net"], monthly_rows),
            ("Per contributor", ["Name", "Due", "Paid", "Outstanding", "Status"], per_contrib_rows),
        ],
        f"collection_report_{suffix}.xlsx",
    )


def compute_contributor_report(fy, fm, ty, tm):
    """Per-contributor paid/outstanding report across an arbitrary month range
    (from fy/fm to ty/tm inclusive), in both summary (totals per contributor)
    and detailed (every period in range) shapes."""
    for y in range(fy, ty + 1):
        ensure_payments_exist(y)
    start_key = fy * 12 + fm
    end_key = ty * 12 + tm
    contributors = Contributor.query.order_by(Contributor.name).all()
    summary = []
    detailed = []
    for c in contributors:
        pmts = [p for p in c.payments if start_key <= (p.year * 12 + p.month) <= end_key]
        if not pmts:
            continue
        pmts.sort(key=lambda p: (p.year, p.month))
        due = sum(float(p.amount) for p in pmts)
        paid_amt = sum(p.total_paid for p in pmts)
        outstanding = due - paid_amt
        row = {
            "name": c.name, "due": due, "paid_amount": paid_amt, "outstanding": outstanding,
            "status": "Paid up" if outstanding <= 0.0001 else "Outstanding",
        }
        summary.append(row)
        detailed.append({
            **row,
            "rows": [
                {
                    "period": f"{MONTH_NAMES[p.month - 1]} {p.year}",
                    "due": float(p.amount), "paid_amount": p.total_paid, "status": p.status,
                    "paid": p.status == "paid",
                    "paid_on": p.last_paid_on,
                }
                for p in pmts
            ],
        })
    total_due = sum(r["due"] for r in summary)
    total_paid = sum(r["paid_amount"] for r in summary)
    return {
        "summary": summary, "detailed": detailed,
        "total_due": total_due, "total_paid": total_paid,
        "total_outstanding": total_due - total_paid,
    }


def _clamp_period(fy, fm, ty, tm):
    fm = min(max(fm, 1), 12)
    tm = min(max(tm, 1), 12)
    if fy * 12 + fm > ty * 12 + tm:
        fy, fm, ty, tm = ty, tm, fy, fm
    return fy, fm, ty, tm


@app.route("/reports/contributors")
@login_required
def contributor_report():
    today = date.today()
    fy = request.args.get("from_year", today.year, type=int)
    fm = request.args.get("from_month", 1, type=int)
    ty = request.args.get("to_year", today.year, type=int)
    tm = request.args.get("to_month", today.month, type=int)
    view = request.args.get("view", "summary")
    if view not in ("summary", "detailed"):
        view = "summary"
    fy, fm, ty, tm = _clamp_period(fy, fm, ty, tm)
    ctx = compute_contributor_report(fy, fm, ty, tm)
    return render_template(
        "contributor_report.html", fy=fy, fm=fm, ty=ty, tm=tm, view=view,
        years=available_years(), month_names=MONTH_NAMES,
        months=list(enumerate(MONTH_NAMES, start=1)), **ctx
    )


@app.route("/reports/contributors/export.xlsx")
@login_required
def export_contributor_report_xlsx():
    today = date.today()
    fy = request.args.get("from_year", today.year, type=int)
    fm = request.args.get("from_month", 1, type=int)
    ty = request.args.get("to_year", today.year, type=int)
    tm = request.args.get("to_month", today.month, type=int)
    fy, fm, ty, tm = _clamp_period(fy, fm, ty, tm)
    ctx = compute_contributor_report(fy, fm, ty, tm)

    summary_rows = [[r["name"], r["due"], r["paid_amount"], r["outstanding"], r["status"]]
                     for r in ctx["summary"]]
    summary_rows.append(["Total", ctx["total_due"], ctx["total_paid"], ctx["total_outstanding"], ""])

    detailed_rows = []
    for r in ctx["detailed"]:
        for row in r["rows"]:
            detailed_rows.append([
                r["name"], row["period"], row["due"], "Paid" if row["paid"] else "Unpaid",
                row["paid_on"].isoformat() if row["paid_on"] else "",
            ])

    suffix = f"{MONTH_NAMES[fm-1]}_{fy}_to_{MONTH_NAMES[tm-1]}_{ty}"
    return build_xlsx(
        [
            ("Summary", ["Name", "Due", "Paid", "Outstanding", "Status"], summary_rows),
            ("Detailed", ["Name", "Period", "Due", "Status", "Paid on"], detailed_rows),
        ],
        f"contributor_report_{suffix}.xlsx",
    )


def compute_income_expense_report(fy, fm, ty, tm):
    """Income (collected) vs. expenses vs. fixed-asset purchases, month by month,
    across an arbitrary from/to range, with totals and a net figure."""
    for y in range(fy, ty + 1):
        ensure_payments_exist(y)
    start_key = fy * 12 + fm
    end_key = ty * 12 + tm

    rows = []
    k = start_key
    while k <= end_key:
        y, m = divmod(k - 1, 12)
        m += 1
        income = sum(p.total_paid for p in Payment.query.filter_by(year=y, month=m).all())
        expenses = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)) \
            .filter(extract("year", Expense.date) == y, extract("month", Expense.date) == m).scalar() or 0
        assets = db.session.query(db.func.coalesce(db.func.sum(FixedAsset.cost), 0)) \
            .filter(extract("year", FixedAsset.purchase_date) == y, extract("month", FixedAsset.purchase_date) == m).scalar() or 0
        income, expenses, assets = float(income), float(expenses), float(assets)
        rows.append({
            "period": f"{MONTH_NAMES[m - 1]} {y}", "year": y, "month": m,
            "income": income, "expenses": expenses, "assets": assets,
            "net": income - expenses - assets,
        })
        k += 1

    # Running balance within the selected range, so it's clear how each month
    # builds toward the total — not just a jump between the last row and Total.
    running = 0.0
    for r in rows:
        running += r["net"]
        r["running_balance"] = running

    total_income = sum(r["income"] for r in rows)
    total_expenses = sum(r["expenses"] for r in rows)
    total_assets = sum(r["assets"] for r in rows)
    return {
        "rows": rows, "total_income": total_income, "total_expenses": total_expenses,
        "total_assets": total_assets, "total_net": total_income - total_expenses - total_assets,
    }


@app.route("/reports/income-expense")
@login_required
def income_expense_report():
    today = date.today()
    fy = request.args.get("from_year", today.year, type=int)
    fm = request.args.get("from_month", 1, type=int)
    ty = request.args.get("to_year", today.year, type=int)
    tm = request.args.get("to_month", today.month, type=int)
    fy, fm, ty, tm = _clamp_period(fy, fm, ty, tm)
    ctx = compute_income_expense_report(fy, fm, ty, tm)
    return render_template(
        "income_expense_report.html", fy=fy, fm=fm, ty=ty, tm=tm,
        years=available_years(), months=list(enumerate(MONTH_NAMES, start=1)), **ctx
    )


@app.route("/reports/income-expense/export.xlsx")
@login_required
def export_income_expense_report_xlsx():
    today = date.today()
    fy = request.args.get("from_year", today.year, type=int)
    fm = request.args.get("from_month", 1, type=int)
    ty = request.args.get("to_year", today.year, type=int)
    tm = request.args.get("to_month", today.month, type=int)
    fy, fm, ty, tm = _clamp_period(fy, fm, ty, tm)
    ctx = compute_income_expense_report(fy, fm, ty, tm)

    rows = [[r["period"], r["income"], r["expenses"], r["assets"], r["net"], r["running_balance"]]
            for r in ctx["rows"]]
    rows.append(["Total", ctx["total_income"], ctx["total_expenses"], ctx["total_assets"], ctx["total_net"], ""])

    suffix = f"{MONTH_NAMES[fm-1]}_{fy}_to_{MONTH_NAMES[tm-1]}_{ty}"
    return build_xlsx(
        [("Income Expense Asset", ["Period", "Income", "Expenses", "Assets bought", "Net", "Running balance"], rows)],
        f"income_expense_report_{suffix}.xlsx",
    )


def compute_balance_report():
    """The real cash position, year by year, with a running balance (cash in
    hand) — built from the exact same _all_cash_txns() ledger as the Cash Account,
    so this report's running balance for any year always matches that year's
    closing balance on the Cash Account page exactly. This covers every real cash
    movement: contributions collected, expenses, fixed-asset purchases, deposits
    received/repaid, and loans given/repaid — not just contributions vs. expenses."""
    txns = _all_cash_txns()
    years = sorted({t["date"].year for t in txns}) or [date.today().year]

    rows = []
    running = 0.0
    for y in years:
        collected = sum(t["amount"] for t in txns if t["date"].year == y and t["kind"] == "in")
        spent = sum(t["amount"] for t in txns if t["date"].year == y and t["kind"] == "out")
        net = collected - spent
        running += net
        rows.append({"year": y, "in": collected, "out": spent, "net": net, "balance": running})

    total_in = sum(r["in"] for r in rows)
    total_out = sum(r["out"] for r in rows)
    return {"rows": rows, "total_in": total_in, "total_out": total_out, "balance": total_in - total_out}


def _cash_account_years():
    years = set(
        y for (y,) in db.session.query(extract("year", PaymentInstalment.paid_date)).distinct().all()
        if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", Expense.date)).distinct().all() if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", FixedAsset.purchase_date)).distinct().all() if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", Deposit.deposit_date)).distinct().all() if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", DepositRepayment.paid_date)).distinct().all() if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", Credit.credit_date)).distinct().all() if y is not None
    )
    years |= set(
        y for (y,) in db.session.query(extract("year", CreditPayment.paid_date)).distinct().all() if y is not None
    )
    years.add(date.today().year)
    return sorted(int(y) for y in years)


def _all_cash_txns():
    """The single source of truth for every actual cash movement the collection has
    ever had: money-in (payment received, deposit received, loan repaid back to us)
    and money-out (expense, fixed-asset purchase, deposit repayment, loan given
    out). Both compute_cash_account (the detailed, per-year ledger) and
    compute_balance_report (the year-by-year running summary) build on this same
    list, so the two pages can never disagree with each other — a figure is only
    ever computed one way, in one place.

    A fixed asset (e.g. the Bajaj) is bought with the group's cash, so its cost
    counts here as a cash outflow even though it's also kept as an asset on record
    in the Bajaj > Fixed Assets section.

    The Loan Account (Creditor/Credit/CreditPayment models internally, kept from
    before the rename) is the mirror image of a Deposit: a Deposit is cash THE
    COLLECTION RECEIVES and later pays back, so it's cash in on creation / cash out
    on repayment. A loan is cash THE COLLECTION GIVES OUT and later gets back, so
    it's the reverse — cash out when the loan (Credit) is recorded, cash in when
    the borrower repays it (CreditPayment)."""
    txns = []
    for pi in PaymentInstalment.query.join(Payment).all():
        p = pi.payment
        txns.append({
            "date": pi.paid_date, "kind": "in",
            "description": f"{p.contributor.name} — contribution ({p.month_name} {p.year})",
            "amount": float(pi.amount),
        })
    for e in Expense.query.all():
        txns.append({
            "date": e.date, "kind": "out",
            "description": f"{e.description} ({e.category})" if e.category else e.description,
            "amount": float(e.amount),
        })
    for a in FixedAsset.query.all():
        txns.append({
            "date": a.purchase_date, "kind": "out",
            "description": f"Fixed asset purchase: {a.name}",
            "amount": float(a.cost),
        })
    for d in Deposit.query.all():
        # Money actually handed over by the depositor — real cash in.
        txns.append({
            "date": d.deposit_date, "kind": "in",
            "description": f"{d.depositor.name} — deposit received",
            "amount": float(d.amount),
        })
    for r in DepositRepayment.query.all():
        # Repaying a deposit instalment is real cash leaving the collection.
        txns.append({
            "date": r.paid_date, "kind": "out",
            "description": f"{r.deposit.depositor.name} — deposit repayment",
            "amount": float(r.amount),
        })
    for ln in Credit.query.all():
        # Giving a loan out is real cash leaving the collection.
        txns.append({
            "date": ln.credit_date, "kind": "out",
            "description": f"{ln.creditor.name} — loan given",
            "amount": float(ln.amount),
        })
    for cp in CreditPayment.query.all():
        # The borrower repaying an instalment is real cash coming back in.
        txns.append({
            "date": cp.paid_date, "kind": "in",
            "description": f"{cp.credit.creditor.name} — loan repayment",
            "amount": float(cp.amount),
        })
    txns.sort(key=lambda t: (t["date"], 0 if t["kind"] == "in" else 1))
    return txns


def compute_cash_account(year):
    """A running cash-book ledger for `year`: every _all_cash_txns() transaction
    dated in `year`, in order, with a running balance — plus the opening balance
    brought forward from every earlier transaction."""
    txns = _all_cash_txns()

    opening_balance = 0.0
    running = 0.0
    rows = []
    for t in txns:
        money_in = t["amount"] if t["kind"] == "in" else 0.0
        money_out = t["amount"] if t["kind"] == "out" else 0.0
        if t["date"].year < year:
            opening_balance += money_in - money_out
            continue
        if t["date"].year > year:
            continue  # txns are sorted ascending, but keep scanning in case of out-of-order dates
        running = (running if rows else opening_balance) + money_in - money_out
        rows.append({
            "date": t["date"], "description": t["description"],
            "in": money_in, "out": money_out, "balance": running,
        })

    total_in = sum(r["in"] for r in rows)
    total_out = sum(r["out"] for r in rows)
    closing_balance = rows[-1]["balance"] if rows else opening_balance
    return {
        "rows": rows, "opening_balance": opening_balance, "closing_balance": closing_balance,
        "total_in": total_in, "total_out": total_out,
    }


def cash_balance_as_of_year_end(year):
    """The real cash-in-hand figure at the end of `year` — the same number the
    Cash Account page shows as its closing balance for that year. Used by the
    Dashboard and the Balance report so every page quotes the identical figure."""
    return compute_cash_account(year)["closing_balance"]


@app.route("/reports/cash-account")
@login_required
def cash_account():
    year = request.args.get("year", date.today().year, type=int)
    ctx = compute_cash_account(year)
    return render_template("cash_account.html", year=year, years=_cash_account_years(), **ctx)


@app.route("/reports/cash-account/export.xlsx")
@login_required
def export_cash_account_xlsx():
    year = request.args.get("year", date.today().year, type=int)
    ctx = compute_cash_account(year)
    rows = [["", "Opening balance", "", "", ctx["opening_balance"]]]
    for r in ctx["rows"]:
        rows.append([r["date"].isoformat(), r["description"], r["in"] or "", r["out"] or "", r["balance"]])
    rows.append(["", "Total", ctx["total_in"], ctx["total_out"], ctx["closing_balance"]])
    return build_xlsx(
        [(f"Cash account {year}", ["Date", "Description", "Money in", "Money out", "Balance"], rows)],
        f"cash_account_{year}.xlsx",
    )


@app.route("/reports/balance")
@login_required
def balance_report():
    ctx = compute_balance_report()
    return render_template("balance_report.html", **ctx)


@app.route("/reports/balance/export.xlsx")
@login_required
def export_balance_report_xlsx():
    ctx = compute_balance_report()
    rows = [[r["year"], r["in"], r["out"], r["net"], r["balance"]] for r in ctx["rows"]]
    rows.append(["Total", ctx["total_in"], ctx["total_out"], ctx["total_in"] - ctx["total_out"], ctx["balance"]])
    return build_xlsx(
        [("Cash position", ["Year", "Money in", "Money out", "Net", "Balance"], rows)],
        "group_balance_report.xlsx",
    )


# -------------------------------------------------------------- Bajaj ------
def _vehicle_totals(start, end):
    """Income/expense totals between two dates (inclusive) — income covers both
    ad-hoc VehicleIncome entries and rental instalments actually paid in that
    window (dated by when they were paid, not the period they're for)."""
    income = db.session.query(db.func.coalesce(db.func.sum(VehicleIncome.amount), 0)) \
        .filter(VehicleIncome.date >= start, VehicleIncome.date <= end).scalar() or 0
    rental_income = sum(
        float(i.amount) for i in RentalInstalment.query
        .filter(RentalInstalment.paid_date >= start, RentalInstalment.paid_date <= end).all()
    )
    expense = db.session.query(db.func.coalesce(db.func.sum(VehicleExpense.amount), 0)) \
        .filter(VehicleExpense.date >= start, VehicleExpense.date <= end).scalar() or 0
    return float(income) + rental_income, float(expense)


def _vehicle_years():
    years = set()
    for model in (VehicleIncome, VehicleExpense):
        years |= {r[0] for r in db.session.query(extract("year", model.date)).distinct()}
    years |= {r[0] for r in db.session.query(extract("year", RentalInstalment.paid_date)).distinct()}
    years.add(date.today().year)
    return sorted({int(y) for y in years}, reverse=True)


def _bajaj_cash_txns():
    """The Bajaj business's own cash movements — separate from the collection's
    main Cash Account (_all_cash_txns). Covers the tuk-tuk's day-to-day income
    and running expenses, plus the one place the two sides of the books overlap:
    a loan from the collection to the Bajaj business (a Credit whose creditor is
    flagged is_bajaj) is cash IN here — money landing in the Bajaj till — and the
    Bajaj business repaying it (a CreditPayment on that same loan) is cash OUT
    here, the mirror of how those same two events show up on the main Loan
    Account (cash out when given, cash in when repaid back to the collection)."""
    txns = []
    for i in VehicleIncome.query.all():
        txns.append({
            "date": i.date, "kind": "in",
            "description": i.description or "Daily income", "amount": float(i.amount),
        })
    for ri in RentalInstalment.query.join(RentalPeriod).all():
        p = ri.period
        txns.append({
            "date": ri.paid_date, "kind": "in",
            "description": f"Rental income ({p.period_start.strftime('%d %b')}–{p.period_end.strftime('%d %b %Y')})",
            "amount": float(ri.amount),
        })
    for e in VehicleExpense.query.all():
        txns.append({
            "date": e.date, "kind": "out",
            "description": f"{e.description} ({e.category})" if e.category else e.description,
            "amount": float(e.amount),
        })
    for ln in Credit.query.join(Creditor).filter(Creditor.is_bajaj.is_(True)).all():
        txns.append({
            "date": ln.credit_date, "kind": "in",
            "description": f"Loan received from the collection ({ln.creditor.name})",
            "amount": float(ln.amount),
        })
    for cp in CreditPayment.query.join(Credit).join(Creditor).filter(Creditor.is_bajaj.is_(True)).all():
        txns.append({
            "date": cp.paid_date, "kind": "out",
            "description": f"Loan repayment to the collection ({cp.credit.creditor.name})",
            "amount": float(cp.amount),
        })
    txns.sort(key=lambda t: (t["date"], 0 if t["kind"] == "in" else 1))
    return txns


def compute_bajaj_cash_account(year):
    """A running cash-book ledger for the Bajaj business in `year` — same shape
    and logic as the collection's compute_cash_account, built from
    _bajaj_cash_txns() instead of _all_cash_txns()."""
    txns = _bajaj_cash_txns()

    opening_balance = 0.0
    running = 0.0
    rows = []
    for t in txns:
        money_in = t["amount"] if t["kind"] == "in" else 0.0
        money_out = t["amount"] if t["kind"] == "out" else 0.0
        if t["date"].year < year:
            opening_balance += money_in - money_out
            continue
        if t["date"].year > year:
            continue
        running = (running if rows else opening_balance) + money_in - money_out
        rows.append({
            "date": t["date"], "description": t["description"],
            "in": money_in, "out": money_out, "balance": running,
        })

    total_in = sum(r["in"] for r in rows)
    total_out = sum(r["out"] for r in rows)
    closing_balance = rows[-1]["balance"] if rows else opening_balance
    return {
        "rows": rows, "opening_balance": opening_balance, "closing_balance": closing_balance,
        "total_in": total_in, "total_out": total_out,
    }


def bajaj_cash_balance():
    """The Bajaj till's current cash-in-hand — the same figure its Cash Account
    page shows as the closing balance for the current year."""
    return compute_bajaj_cash_account(date.today().year)["closing_balance"]


def _bajaj_cash_account_years():
    years = set()
    for model in (VehicleIncome, VehicleExpense):
        years |= {r[0] for r in db.session.query(extract("year", model.date)).distinct() if r[0] is not None}
    years |= {
        r[0] for r in db.session.query(extract("year", RentalInstalment.paid_date)).distinct()
        if r[0] is not None
    }
    years |= {
        r[0] for r in db.session.query(extract("year", Credit.credit_date))
        .join(Creditor).filter(Creditor.is_bajaj.is_(True)).distinct() if r[0] is not None
    }
    years |= {
        r[0] for r in db.session.query(extract("year", CreditPayment.paid_date))
        .join(Credit).join(Creditor).filter(Creditor.is_bajaj.is_(True)).distinct() if r[0] is not None
    }
    years.add(date.today().year)
    return sorted(int(y) for y in years)


@app.route("/bajaj")
@login_required
def bajaj_dashboard():
    today = date.today()
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)
    ensure_rental_periods_exist(today)

    day_income, day_expense = _vehicle_totals(today, today)
    month_income, month_expense = _vehicle_totals(month_start, today)
    year_income, year_expense = _vehicle_totals(year_start, today)

    all_time_vehicle_income = db.session.query(db.func.coalesce(db.func.sum(VehicleIncome.amount), 0)).scalar() or 0
    all_time_rental_income = sum(float(i.amount) for i in RentalInstalment.query.all())
    all_time_income = float(all_time_vehicle_income) + all_time_rental_income
    all_time_expense = db.session.query(db.func.coalesce(db.func.sum(VehicleExpense.amount), 0)).scalar() or 0
    total_assets = db.session.query(db.func.coalesce(db.func.sum(FixedAsset.cost), 0)).scalar() or 0

    recent_income = VehicleIncome.query.order_by(VehicleIncome.date.desc(), VehicleIncome.id.desc()).limit(8).all()
    recent_expenses = VehicleExpense.query.order_by(VehicleExpense.date.desc(), VehicleExpense.id.desc()).limit(8).all()
    assets = FixedAsset.query.order_by(FixedAsset.purchase_date.desc()).all()

    # Outstanding loans from the collection to the Bajaj business (if any borrower
    # is flagged is_bajaj) — offered on the Withdraw cash form as "repay a loan".
    bajaj_loans_outstanding = [
        c for c in Credit.query.join(Creditor).filter(Creditor.is_bajaj.is_(True)).all()
        if c.outstanding_amount > 0.01
    ]

    unpaid_periods = [p for p in RentalPeriod.query.all() if p.outstanding_amount > 0.01]
    rental_outstanding_total = sum(p.outstanding_amount for p in unpaid_periods)

    return render_template(
        "bajaj_dashboard.html", today=today,
        day_income=day_income, day_expense=day_expense, day_net=day_income - day_expense,
        month_income=month_income, month_expense=month_expense, month_net=month_income - month_expense,
        year_income=year_income, year_expense=year_expense, year_net=year_income - year_expense,
        lifetime_net=all_time_income - float(all_time_expense),
        total_assets=float(total_assets),
        recent_income=recent_income, recent_expenses=recent_expenses, assets=assets,
        cash_balance=bajaj_cash_balance(), bajaj_loans_outstanding=bajaj_loans_outstanding,
        rental_outstanding_total=rental_outstanding_total, rental_unpaid_count=len(unpaid_periods),
    )


@app.route("/bajaj/rental")
@login_required
def bajaj_rental():
    today = date.today()
    ensure_rental_periods_exist(today)
    year = request.args.get("year", today.year, type=int)
    years = sorted(
        {p.period_start.year for p in RentalPeriod.query.all()} | {today.year},
        reverse=True,
    )
    periods = (
        RentalPeriod.query.filter(extract("year", RentalPeriod.period_start) == year)
        .order_by(RentalPeriod.period_start.desc()).all()
    )
    total_due = sum(float(p.amount) for p in periods)
    total_paid = sum(p.total_paid for p in periods)
    return render_template(
        "bajaj_rental.html", periods=periods, year=year, years=years,
        total_due=total_due, total_paid=total_paid, total_outstanding=total_due - total_paid,
        today_iso=today.isoformat(), rate=BAJAJ_RENTAL_RATE,
        interval_days=BAJAJ_RENTAL_INTERVAL_DAYS,
    )


@app.route("/bajaj/rental/export.xlsx")
@login_required
def export_bajaj_rental_xlsx():
    today = date.today()
    ensure_rental_periods_exist(today)
    year = request.args.get("year", today.year, type=int)
    periods = (
        RentalPeriod.query.filter(extract("year", RentalPeriod.period_start) == year)
        .order_by(RentalPeriod.period_start).all()
    )
    headers = ["Period Start", "Period End", "Due", "Paid", "Outstanding", "Status", "Last Paid On"]
    rows = [
        [p.period_start.isoformat(), p.period_end.isoformat(), float(p.amount), p.total_paid,
         p.outstanding_amount, p.status.capitalize(),
         p.last_paid_on.isoformat() if p.last_paid_on else ""]
        for p in periods
    ]
    total_due = sum(float(p.amount) for p in periods)
    total_paid = sum(p.total_paid for p in periods)
    rows.append(["Total", "", total_due, total_paid, total_due - total_paid, "", ""])
    sheets = [(f"Bajaj Rental {year}", headers, rows)]
    return build_xlsx(sheets, f"bajaj_rental_{year}.xlsx")


@app.route("/bajaj/rental/<int:period_id>/mark-paid", methods=["POST"])
@editor_required
def mark_rental_period_paid(period_id):
    p = RentalPeriod.query.get_or_404(period_id)
    next_url = request.form.get("next") or url_for("bajaj_rental")
    if p.outstanding_amount <= 0.0001:
        flash("That rental period is already fully paid.", "info")
        return redirect(next_url)
    d = _parse_date(request.form.get("paid_on"), default=date.today())
    amt = p.outstanding_amount
    db.session.add(RentalInstalment(period_id=p.id, amount=amt, paid_date=d))
    log_activity(f"Marked the Bajaj rental for {p.period_start.strftime('%d %b')}–"
                 f"{p.period_end.strftime('%d %b %Y')} paid in full (${amt:.2f})")
    db.session.commit()
    flash("Rental period marked paid in full.", "success")
    return redirect(next_url)


@app.route("/bajaj/rental/<int:period_id>/instalments/add", methods=["POST"])
@editor_required
def add_rental_instalment(period_id):
    p = RentalPeriod.query.get_or_404(period_id)
    next_url = request.form.get("next") or url_for("bajaj_rental")
    amount = request.form.get("amount", "0").strip() or "0"
    amount = float(amount)
    if amount <= 0:
        flash("Payment amount must be greater than zero.", "danger")
        return redirect(next_url)
    if amount > p.outstanding_amount + 0.01:
        flash(f"That's more than the ${p.outstanding_amount:.2f} still outstanding for "
              f"{p.period_start.strftime('%d %b')}–{p.period_end.strftime('%d %b %Y')}.", "danger")
        return redirect(next_url)
    d = _parse_date(request.form.get("paid_on"), default=date.today())
    note = request.form.get("note", "").strip()
    db.session.add(RentalInstalment(period_id=p.id, amount=amount, paid_date=d, note=note))
    log_activity(f"Recorded a partial rental payment of ${amount:.2f} for "
                 f"{p.period_start.strftime('%d %b')}–{p.period_end.strftime('%d %b %Y')}")
    db.session.commit()
    flash(f"Recorded ${amount:.2f} toward that rental period.", "success")
    return redirect(next_url)


@app.route("/bajaj/rental/instalments/<int:instalment_id>/delete", methods=["POST"])
@editor_required
def delete_rental_instalment(instalment_id):
    i = RentalInstalment.query.get_or_404(instalment_id)
    next_url = request.form.get("next") or url_for("bajaj_rental")
    p = i.period
    log_activity(f"Removed a ${float(i.amount):.2f} rental-payment instalment for "
                 f"{p.period_start.strftime('%d %b')}–{p.period_end.strftime('%d %b %Y')}")
    db.session.delete(i)
    db.session.commit()
    flash("Rental payment instalment removed.", "success")
    return redirect(next_url)


@app.route("/bajaj/income/add", methods=["POST"])
@editor_required
def add_vehicle_income():
    try:
        d = datetime.strptime(request.form.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    amount = request.form.get("amount", "0").strip() or "0"
    description = request.form.get("description", "").strip()
    db.session.add(VehicleIncome(date=d, amount=float(amount), description=description))
    log_activity(f"Recorded Bajaj income: {description or 'income'} — ${float(amount):.2f}")
    db.session.commit()
    flash("Bajaj income recorded.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/income/<int:income_id>/edit", methods=["POST"])
@editor_required
def edit_vehicle_income(income_id):
    i = VehicleIncome.query.get_or_404(income_id)
    d = _parse_date(request.form.get("date"), default=i.date)
    amount = request.form.get("amount", "").strip()
    i.date = d
    if amount:
        i.amount = float(amount)
    i.description = request.form.get("description", "").strip()
    log_activity(f"Edited Bajaj income entry: {i.description or 'income'} — ${float(i.amount):.2f}")
    db.session.commit()
    flash("Income entry updated.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/income/<int:income_id>/delete", methods=["POST"])
@editor_required
def delete_vehicle_income(income_id):
    i = VehicleIncome.query.get_or_404(income_id)
    log_activity(f"Deleted Bajaj income entry: {i.description or 'income'} — ${float(i.amount):.2f}")
    db.session.delete(i)
    db.session.commit()
    flash("Income entry deleted.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/expenses/add", methods=["POST"])
@editor_required
def add_vehicle_expense():
    try:
        d = datetime.strptime(request.form.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    description = request.form.get("description", "").strip()
    category = request.form.get("category", "").strip() or "Fuel"
    amount = request.form.get("amount", "0").strip() or "0"
    if not description:
        flash("Description is required.", "danger")
        return redirect(request.form.get("next") or url_for("bajaj_dashboard"))
    db.session.add(VehicleExpense(date=d, description=description, category=category, amount=float(amount)))
    log_activity(f"Recorded Bajaj expense: {description} — ${float(amount):.2f} ({category})")
    db.session.commit()
    flash("Bajaj expense recorded.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/expenses/<int:expense_id>/edit", methods=["POST"])
@editor_required
def edit_vehicle_expense(expense_id):
    e = VehicleExpense.query.get_or_404(expense_id)
    description = request.form.get("description", "").strip()
    if not description:
        flash("Description is required.", "danger")
        return redirect(request.form.get("next") or url_for("bajaj_dashboard"))
    e.date = _parse_date(request.form.get("date"), default=e.date)
    e.description = description
    e.category = request.form.get("category", "").strip() or e.category
    amount = request.form.get("amount", "").strip()
    if amount:
        e.amount = float(amount)
    log_activity(f"Edited Bajaj expense: {e.description} — ${float(e.amount):.2f}")
    db.session.commit()
    flash("Expense entry updated.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/expenses/<int:expense_id>/delete", methods=["POST"])
@editor_required
def delete_vehicle_expense(expense_id):
    e = VehicleExpense.query.get_or_404(expense_id)
    log_activity(f"Deleted Bajaj expense: {e.description} — ${float(e.amount):.2f}")
    db.session.delete(e)
    db.session.commit()
    flash("Expense entry deleted.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/assets/add", methods=["POST"])
@editor_required
def add_fixed_asset():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Asset name is required.", "danger")
        return redirect(url_for("bajaj_dashboard"))
    try:
        d = datetime.strptime(request.form.get("purchase_date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    description = request.form.get("description", "").strip()
    category = request.form.get("category", "").strip() or "Vehicle"
    cost = request.form.get("cost", "0").strip() or "0"
    db.session.add(FixedAsset(
        name=name, description=description, category=category,
        cost=float(cost), purchase_date=d,
    ))
    log_activity(f"Added fixed asset '{name}' — ${float(cost):.2f}")
    db.session.commit()
    flash(f"Added fixed asset: {name}.", "success")
    return redirect(url_for("bajaj_dashboard"))


@app.route("/bajaj/assets/<int:asset_id>/edit", methods=["POST"])
@editor_required
def edit_fixed_asset(asset_id):
    a = FixedAsset.query.get_or_404(asset_id)
    name = request.form.get("name", "").strip()
    if not name:
        flash("Asset name is required.", "danger")
        return redirect(url_for("bajaj_dashboard"))
    a.name = name
    a.description = request.form.get("description", "").strip()
    a.category = request.form.get("category", "").strip() or a.category
    a.purchase_date = _parse_date(request.form.get("purchase_date"), default=a.purchase_date)
    cost = request.form.get("cost", "").strip()
    if cost:
        a.cost = float(cost)
    log_activity(f"Updated fixed asset '{a.name}'")
    db.session.commit()
    flash(f"Updated asset: {a.name}.", "success")
    return redirect(url_for("bajaj_dashboard"))


@app.route("/bajaj/assets/<int:asset_id>/delete", methods=["POST"])
@editor_required
def delete_fixed_asset(asset_id):
    a = FixedAsset.query.get_or_404(asset_id)
    log_activity(f"Deleted fixed asset '{a.name}'")
    db.session.delete(a)
    db.session.commit()
    flash(f"Deleted asset: {a.name}.", "success")
    return redirect(url_for("bajaj_dashboard"))


@app.route("/bajaj/cash-account")
@login_required
def bajaj_cash_account():
    year = request.args.get("year", date.today().year, type=int)
    ctx = compute_bajaj_cash_account(year)
    bajaj_loans_outstanding = [
        c for c in Credit.query.join(Creditor).filter(Creditor.is_bajaj.is_(True)).all()
        if c.outstanding_amount > 0.01
    ]
    return render_template(
        "bajaj_cash_account.html", year=year, years=_bajaj_cash_account_years(),
        bajaj_loans_outstanding=bajaj_loans_outstanding, today=date.today(), **ctx
    )


@app.route("/bajaj/cash-account/export.xlsx")
@login_required
def export_bajaj_cash_account_xlsx():
    year = request.args.get("year", date.today().year, type=int)
    ctx = compute_bajaj_cash_account(year)
    rows = [["", "Opening balance", "", "", ctx["opening_balance"]]]
    for r in ctx["rows"]:
        rows.append([r["date"].isoformat(), r["description"], r["in"] or "", r["out"] or "", r["balance"]])
    rows.append(["", "Total", ctx["total_in"], ctx["total_out"], ctx["closing_balance"]])
    return build_xlsx(
        [(f"Bajaj cash account {year}", ["Date", "Description", "Money in", "Money out", "Balance"], rows)],
        f"bajaj_cash_account_{year}.xlsx",
    )


@app.route("/bajaj/withdraw", methods=["POST"])
@editor_required
def bajaj_withdraw_cash():
    """Take cash out of the Bajaj till. Either a general withdrawal/expense
    (recorded as a VehicleExpense) or repaying a loan the Bajaj business owes
    back to the collection (recorded as a CreditPayment on that loan) — either
    way it shows up as money out on the Bajaj Cash Account."""
    next_url = request.form.get("next") or url_for("bajaj_cash_account")
    purpose = request.form.get("purpose", "general")
    amount = request.form.get("amount", "0").strip() or "0"
    amount = float(amount)
    if amount <= 0:
        flash("Withdrawal amount must be greater than zero.", "danger")
        return redirect(next_url)
    d = _parse_date(request.form.get("date"), default=date.today())
    note = request.form.get("note", "").strip()

    if purpose == "repay_loan":
        credit_id = request.form.get("credit_id", type=int)
        cr = Credit.query.get(credit_id) if credit_id else None
        if not cr or not cr.creditor.is_bajaj:
            flash("Please choose which loan this withdrawal is repaying.", "danger")
            return redirect(next_url)
        if amount > cr.outstanding_amount + 0.01:
            flash(f"That's more than the ${cr.outstanding_amount:.2f} still outstanding on this loan.", "danger")
            return redirect(next_url)
        db.session.add(CreditPayment(credit_id=cr.id, amount=amount, paid_date=d, note=note))
        log_activity(f"Withdrew ${amount:.2f} from the Bajaj till to repay {cr.creditor.name}")
        db.session.commit()
        flash(f"Withdrew ${amount:.2f} to repay {cr.creditor.name}.", "success")
    else:
        description = note or "Cash withdrawal"
        db.session.add(VehicleExpense(date=d, description=description, category="Cash withdrawal", amount=amount))
        log_activity(f"Withdrew ${amount:.2f} from the Bajaj till ({description})")
        db.session.commit()
        flash(f"Withdrew ${amount:.2f} from the Bajaj till.", "success")
    return redirect(next_url)


def compute_bajaj_reports(period, year, month, day):
    rows = []
    income_items = []
    expense_items = []
    year_blocks = []

    if period == "all":
        total_income = total_expense = 0.0
        for y in sorted(_vehicle_years()):
            y_income = y_expense = 0.0
            y_rows = []
            for m in range(1, 13):
                last_day = monthrange(y, m)[1]
                m_start, m_end = date(y, m, 1), date(y, m, last_day)
                inc, exp = _vehicle_totals(m_start, m_end)
                y_rows.append({"label": MONTH_NAMES[m - 1], "income": inc, "expense": exp, "net": inc - exp})
                y_income += inc
                y_expense += exp
            year_blocks.append({
                "year": y, "rows": y_rows,
                "total_income": y_income, "total_expense": y_expense, "net": y_income - y_expense,
            })
            total_income += y_income
            total_expense += y_expense

    elif period == "day":
        income, expense = _vehicle_totals(day, day)
        income_items = list(VehicleIncome.query.filter_by(date=day).order_by(VehicleIncome.id).all())
        for ri in RentalInstalment.query.filter_by(paid_date=day).all():
            income_items.append(ri)
        expense_items = VehicleExpense.query.filter_by(date=day).order_by(VehicleExpense.id).all()
        total_income, total_expense = income, expense

    elif period == "year":
        total_income = total_expense = 0.0
        for m in range(1, 13):
            last_day = monthrange(year, m)[1]
            m_start, m_end = date(year, m, 1), date(year, m, last_day)
            inc, exp = _vehicle_totals(m_start, m_end)
            rows.append({"label": MONTH_NAMES[m - 1], "income": inc, "expense": exp, "net": inc - exp})
            total_income += inc
            total_expense += exp

    else:  # month
        last_day = monthrange(year, month)[1]
        total_income = total_expense = 0.0
        for d in range(1, last_day + 1):
            the_day = date(year, month, d)
            inc, exp = _vehicle_totals(the_day, the_day)
            rows.append({"label": the_day.strftime("%d %b"), "income": inc, "expense": exp, "net": inc - exp})
            total_income += inc
            total_expense += exp

    return {
        "rows": rows, "income_items": income_items, "expense_items": expense_items,
        "year_blocks": year_blocks,
        "total_income": total_income, "total_expense": total_expense, "net": total_income - total_expense,
    }


def _parse_bajaj_report_args():
    today = date.today()
    period = request.args.get("period", "month")  # day | month | year | all
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)
    day = _parse_date(request.args.get("day"), default=today)
    return period, year, month, day


@app.route("/bajaj/reports")
@login_required
def bajaj_reports():
    period, year, month, day = _parse_bajaj_report_args()
    ctx = compute_bajaj_reports(period, year, month, day)
    return render_template(
        "bajaj_reports.html", period=period, year=year, month=month, day=day,
        years=_vehicle_years(), months=list(enumerate(MONTH_NAMES, start=1)), **ctx
    )


@app.route("/bajaj/reports/export.xlsx")
@login_required
def export_bajaj_reports_xlsx():
    period, year, month, day = _parse_bajaj_report_args()
    ctx = compute_bajaj_reports(period, year, month, day)

    if period == "day":
        income_rows = [[i.description or "", float(i.amount)] for i in ctx["income_items"]]
        expense_rows = [[e.description, e.category, float(e.amount)] for e in ctx["expense_items"]]
        sheets = [
            (f"Income {day}", ["Description", "Amount"], income_rows),
            (f"Expenses {day}", ["Description", "Category", "Amount"], expense_rows),
        ]
        suffix = day.isoformat()
    elif period == "all":
        rows = []
        for yb in ctx["year_blocks"]:
            for r in yb["rows"]:
                rows.append([yb["year"], r["label"], r["income"], r["expense"], r["net"]])
            rows.append([yb["year"], "Year total", yb["total_income"], yb["total_expense"], yb["net"]])
        rows.append(["", "Grand total", ctx["total_income"], ctx["total_expense"], ctx["net"]])
        sheets = [(f"Bajaj all-time", ["Year", "Month", "Income", "Expenses", "Net"], rows)]
        suffix = "all_time"
    else:
        label_header = "Day" if period == "month" else "Month"
        rows = [[r["label"], r["income"], r["expense"], r["net"]] for r in ctx["rows"]]
        rows.append(["Total", ctx["total_income"], ctx["total_expense"], ctx["net"]])
        sheets = [(f"Bajaj {period} {year}", [label_header, "Income", "Expenses", "Net"], rows)]
        suffix = f"{year}" + (f"_{MONTH_NAMES[month-1]}" if period == "month" else "")

    return build_xlsx(sheets, f"bajaj_report_{period}_{suffix}.xlsx")


# ------------------------------------------------- Bajaj rental mgmt report -
def _rental_period_years():
    years = {r[0] for r in db.session.query(extract("year", RentalPeriod.period_start)).distinct()}
    years.add(date.today().year)
    return sorted({int(y) for y in years})


def _summarize_rental_periods(periods):
    """The Bajaj works one day, then rests one day — a 2-day period covers one
    rented (working) day and one day off, billed together as one $15 charge.
    So rented days = number of periods (one working day each), not the full
    2-day span of each period."""
    amount_due = sum(float(p.amount) for p in periods)
    amount_collected = sum(p.total_paid for p in periods)
    return {
        "periods_due": len(periods),
        "rented_days": len(periods),
        "full_count": sum(1 for p in periods if p.status == "paid"),
        "partial_count": sum(1 for p in periods if p.status == "partial"),
        "unpaid_count": sum(1 for p in periods if p.status == "unpaid"),
        "amount_due": amount_due,
        "amount_collected": amount_collected,
        "balance": amount_due - amount_collected,
    }


def compute_bajaj_rental_report(view, year):
    """Management view of the Bajaj rental schedule: how many rental periods
    (projected rented days) fell in each month/year, and how many of those
    were received in full, part-paid, or still outstanding, plus the $
    balance still owed. view: 'month' (one row per month of `year`) or
    'year' (one row per year, across the whole rental history)."""
    ensure_rental_periods_exist()
    rows = []

    if view == "year":
        for y in _rental_period_years():
            periods = RentalPeriod.query.filter(extract("year", RentalPeriod.period_start) == y).all()
            rows.append({"label": str(y), **_summarize_rental_periods(periods)})
    else:  # month
        for m in range(1, 13):
            last_day = monthrange(year, m)[1]
            m_start, m_end = date(year, m, 1), date(year, m, last_day)
            periods = RentalPeriod.query.filter(
                RentalPeriod.period_start >= m_start, RentalPeriod.period_start <= m_end
            ).all()
            rows.append({"label": MONTH_NAMES[m - 1], **_summarize_rental_periods(periods)})

    totals = {
        key: sum(r[key] for r in rows)
        for key in ("periods_due", "rented_days", "full_count", "partial_count",
                    "unpaid_count", "amount_due", "amount_collected", "balance")
    }
    return {"rows": rows, "totals": totals}


def _parse_bajaj_rental_report_args():
    view = request.args.get("view", "month")  # month | year
    year = request.args.get("year", date.today().year, type=int)
    return view, year


@app.route("/bajaj/rental/report")
@login_required
def bajaj_rental_report():
    view, year = _parse_bajaj_rental_report_args()
    ctx = compute_bajaj_rental_report(view, year)
    return render_template(
        "bajaj_rental_report.html", view=view, year=year, years=_rental_period_years(), **ctx
    )


@app.route("/bajaj/rental/report/export.xlsx")
@login_required
def export_bajaj_rental_report_xlsx():
    view, year = _parse_bajaj_rental_report_args()
    ctx = compute_bajaj_rental_report(view, year)
    label_header = "Month" if view == "month" else "Year"
    headers = [label_header, "Periods Due", "Rented Days", "Paid in Full", "Partial", "Unpaid",
               "Amount Due", "Amount Collected", "Balance"]
    rows = [
        [r["label"], r["periods_due"], r["rented_days"], r["full_count"], r["partial_count"],
         r["unpaid_count"], r["amount_due"], r["amount_collected"], r["balance"]]
        for r in ctx["rows"]
    ]
    t = ctx["totals"]
    rows.append(["Total", t["periods_due"], t["rented_days"], t["full_count"], t["partial_count"],
                 t["unpaid_count"], t["amount_due"], t["amount_collected"], t["balance"]])
    suffix = f"{year}" if view == "month" else "all_years"
    sheets = [(f"Bajaj Rental Report", headers, rows)]
    return build_xlsx(sheets, f"bajaj_rental_report_{view}_{suffix}.xlsx")


# --------------------------------------------------------- bootstrap -------
def seed_if_empty():
    """Seed demo data matching the group's historical 2025 spreadsheet, only on a fresh DB."""
    if Contributor.query.count() > 0:
        return
    names = ["Mohamed", "Ahmed", "Nimco", "Abdirisaq", "Nasro", "Sagal"]
    contributors = []
    for n in names:
        c = Contributor(name=n, monthly_amount=30)
        db.session.add(c)
        contributors.append(c)
    db.session.commit()

    for c in contributors:
        db.session.add(ContributionRate(
            contributor_id=c.id, amount=30, effective_from=date(2025, 1, 1), note="Initial rate",
        ))
        for m in range(1, 13):
            db.session.add(Payment(
                contributor_id=c.id, year=2025, month=m, amount=30,
                paid=True, paid_on=date(2025, m, min(28, 1)),
            ))
    db.session.add(Expense(
        date=date(2025, 1, 1), description="Expenses carried over from Sheet8",
        category="General", amount=380,
    ))
    db.session.add(FixedAsset(
        name="Bajaj Tuk-Tuk", description="Group-owned Bajaj RE",
        category="Vehicle", cost=2340, purchase_date=date(2025, 1, 1),
    ))
    db.session.commit()


def fix_legacy_joined_dates():
    """Contributors created before 'start date' existed got joined_on defaulted to
    the day the app was deployed. Correct it from their actual earliest payment
    record, so "since ..." and year reports aren't misleading."""
    changed = False
    for c in Contributor.query.all():
        earliest = c.payments.order_by(Payment.year.asc(), Payment.month.asc()).first()
        if earliest:
            earliest_date = date(earliest.year, earliest.month, 1)
            if not c.joined_on or earliest_date < c.joined_on:
                c.joined_on = earliest_date
                changed = True
                earliest_rate = c.rates.order_by(ContributionRate.effective_from.asc()).first()
                if earliest_rate and earliest_rate.effective_from > earliest_date:
                    earliest_rate.effective_from = earliest_date
    if changed:
        db.session.commit()


def backfill_rate_history():
    """For contributors created before rate history existed, seed one rate entry
    from their current monthly_amount so reports keep working."""
    changed = False
    for c in Contributor.query.all():
        if c.rates.count() == 0:
            db.session.add(ContributionRate(
                contributor_id=c.id, amount=c.monthly_amount,
                effective_from=c.joined_on or date(2025, 1, 1), note="Initial rate",
            ))
            changed = True
    if changed:
        db.session.commit()


def seed_admin_if_empty():
    """Create the first admin account on a fresh database."""
    if User.query.count() > 0:
        return
    password = os.environ.get("ADMIN_PASSWORD") or secrets_module.token_urlsafe(9)
    admin = User(username="admin", role="admin", must_change_password=True)
    admin.set_password(password)
    db.session.add(admin)
    db.session.commit()
    if os.environ.get("ADMIN_PASSWORD"):
        print("==> Admin account created: username 'admin', password set from ADMIN_PASSWORD env var.")
    else:
        print(f"==> Admin account created: username 'admin', password '{password}' "
              f"(generated — set ADMIN_PASSWORD env var to choose your own). "
              f"You'll be asked to change it on first login.")


def _one_time_add_depositor_column():
    """One-off, non-destructive: the deposits table is moving from a contributor_id
    FK to a new, separate depositor_id FK (depositors table), so depositors no
    longer have to be existing monthly Contributors. Rather than dropping/rebuilding
    the table, this just adds the new nullable depositor_id column and relaxes the
    old contributor_id column's NOT NULL constraint — no existing data is touched
    or removed (deposits had zero rows at the time of this change anyway, confirmed
    via diagnostic). On a fresh database, deposits is already created with the
    current (depositor_id-only) schema by create_all(), so this is a no-op there."""
    from sqlalchemy import inspect as sa_inspect
    inspector = sa_inspect(db.engine)
    if "deposits" not in inspector.get_table_names():
        return
    columns = [c["name"] for c in inspector.get_columns("deposits")]
    if "depositor_id" not in columns:
        db.session.execute(db.text(
            "ALTER TABLE deposits ADD COLUMN depositor_id INTEGER REFERENCES depositors(id)"
        ))
    if "contributor_id" in columns:
        db.session.execute(db.text(
            "ALTER TABLE deposits ALTER COLUMN contributor_id DROP NOT NULL"
        ))
    db.session.commit()


def _one_time_add_creditor_is_bajaj_column():
    """One-off, non-destructive: adds the new is_bajaj flag column to the existing
    creditors table (used to link the Bajaj business's borrower record to its own
    Bajaj Cash Account). On a fresh database, creditors is already created with
    this column by create_all(), so this is a no-op there."""
    from sqlalchemy import inspect as sa_inspect
    inspector = sa_inspect(db.engine)
    if "creditors" not in inspector.get_table_names():
        return
    columns = [c["name"] for c in inspector.get_columns("creditors")]
    if "is_bajaj" not in columns:
        db.session.execute(db.text(
            "ALTER TABLE creditors ADD COLUMN is_bajaj BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        db.session.commit()


def _one_time_migrate_legacy_payments_to_instalments():
    """One-off, non-destructive: contributions now support partial/instalment
    payments (PaymentInstalment), replacing the old single paid/paid_on flag.
    Every Payment that was already marked fully paid under the old system, but
    has no instalment recorded yet, gets one instalment created for it (the full
    amount, dated on the old paid_on — or today if that was somehow never set),
    so no payment history is lost and the Cash Account/Dashboard/Reports (which
    now all read PaymentInstalment, not the old paid/paid_on columns) keep
    showing every contribution ever actually recorded. Safe to run every
    deploy — it only acts on a payment that still has zero instalments."""
    legacy_paid = Payment.query.filter_by(paid=True).all()
    changed = False
    for p in legacy_paid:
        if p.instalments.count() > 0:
            continue
        db.session.add(PaymentInstalment(
            payment_id=p.id, amount=p.amount,
            paid_date=p.paid_on or date.today(),
            note="Migrated from the old mark-paid flag",
        ))
        changed = True
    if changed:
        db.session.commit()


def _one_time_backfill_rental_payments_nov24_to_dec16():
    """One-off: apply MRAhmed's own kept Bajaj rental payment log for the
    first 12 rental periods (24 Nov - 16 Dec 2025) as recorded instalments —
    8 paid in full, 16 Dec paid $10 of its $15 (partial), 28 Nov/8 Dec/12 Dec
    left unpaid as per that log. Safe to run every deploy: skips entirely
    once this backfill's own marker note is found on any instalment."""
    marker = "Imported from payment log (24 Nov-16 Dec 2025)"
    if RentalInstalment.query.filter_by(note=marker).first():
        return
    paid_in_full = [
        date(2025, 11, 24), date(2025, 11, 26), date(2025, 11, 30),
        date(2025, 12, 2), date(2025, 12, 4), date(2025, 12, 6),
        date(2025, 12, 10), date(2025, 12, 14),
    ]
    for d in paid_in_full:
        p = RentalPeriod.query.filter_by(period_start=d).first()
        if p and p.outstanding_amount > 0.01:
            db.session.add(RentalInstalment(
                period_id=p.id, amount=p.outstanding_amount,
                paid_date=d, note=marker,
            ))
    # 16 Dec 2025 — $10 of the $15 due (partial)
    p16 = RentalPeriod.query.filter_by(period_start=date(2025, 12, 16)).first()
    if p16 and p16.outstanding_amount > 0.01:
        db.session.add(RentalInstalment(
            period_id=p16.id, amount=min(10.0, p16.outstanding_amount),
            paid_date=date(2025, 12, 16), note=marker,
        ))
    db.session.commit()


def _one_time_realign_rental_schedule_to_pure_cadence():
    """One-off: a previous version of this app applied two 1-day drift
    corrections around 3-14 Jan 2026 (to match what looked, from the payment
    log alone, like a real-world slip). MRAhmed's own day-count spreadsheet
    confirmed the true schedule is a pure, unbroken every-2-days cadence
    with no slips at all, so that drift is removed (BAJAJ_RENTAL_DRIFT_DATES
    is now empty) and the periods already created under the old drifted
    schedule are re-dated back onto the pure cadence here, without losing any
    recorded payment:
      - 3 Jan 2026's period is extended from a 1-day span to the normal
        2-day span (3-4 Jan).
      - 4/6/8/10/12 Jan 2026 are re-dated to 5/7/9/11/13 Jan — a straight
        1-day shift; each period's existing instalments move with it since
        they're keyed by period_id, not by date.
      - The old 14 Jan 2026 period has no slot in the pure cadence (it only
        existed because of the two drift corrections), so its payment is
        folded into the re-dated 13 Jan period rather than being deleted.
    Guarded on the presence of the old 4 Jan 2026 date — skips entirely once
    the realignment has been done."""
    p4 = RentalPeriod.query.filter_by(period_start=date(2026, 1, 4)).first()
    if not p4:
        return
    p3 = RentalPeriod.query.filter_by(period_start=date(2026, 1, 3)).first()
    if p3:
        p3.period_end = date(2026, 1, 4)
    shifts = [
        (date(2026, 1, 4), date(2026, 1, 5), date(2026, 1, 6)),
        (date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)),
        (date(2026, 1, 8), date(2026, 1, 9), date(2026, 1, 10)),
        (date(2026, 1, 10), date(2026, 1, 11), date(2026, 1, 12)),
        (date(2026, 1, 12), date(2026, 1, 13), date(2026, 1, 14)),
    ]
    renamed = {}
    for old_start, new_start, new_end in shifts:
        p = RentalPeriod.query.filter_by(period_start=old_start).first()
        if p:
            p.period_start = new_start
            p.period_end = new_end
            renamed[new_start] = p
    p_orphan = RentalPeriod.query.filter_by(period_start=date(2026, 1, 14)).first()
    p13 = renamed.get(date(2026, 1, 13))
    if p_orphan and p13 and p_orphan.id != p13.id:
        for inst in list(p_orphan.instalments):
            inst.period_id = p13.id
            inst.note = (inst.note + " " if inst.note else "") + \
                "(merged from the old 14 Jan 2026 period when the schedule was realigned to the pure every-2-days cadence)"
        # Flush the re-parenting first — otherwise the "delete-orphan" cascade
        # on the relationship can still remove these instalments along with
        # p_orphan, since a lazy="dynamic" relationship doesn't track the
        # reassignment as a collection change until it's been written.
        db.session.flush()
        db.session.delete(p_orphan)
    db.session.commit()


def _one_time_fix_rental_instalment_paid_dates_after_realign():
    """Follow-up to _one_time_realign_rental_schedule_to_pure_cadence: that
    migration re-dated period_start/period_end but left each instalment's
    paid_date untouched. paid_date was always just a stand-in for the
    period's own start date here (set that way by the original payment-log
    backfill, not independently verified), so the Bajaj day-by-day income
    report — which goes by paid_date, not by the period it belongs to — kept
    showing income landing on the old, pre-realign days (4/6/12 Jan 2026)
    instead of the periods' new dates (5/7/13 Jan). Shifts those stale
    paid_dates the same way the periods were shifted. Safe to run every
    deploy: a no-op once there's nothing left at the old dates."""
    shifts = {
        date(2026, 1, 4): date(2026, 1, 5),
        date(2026, 1, 6): date(2026, 1, 7),
        date(2026, 1, 12): date(2026, 1, 13),
    }
    stale = RentalInstalment.query.filter(RentalInstalment.paid_date.in_(shifts.keys())).all()
    if not stale:
        return
    for inst in stale:
        inst.paid_date = shifts[inst.paid_date]
    db.session.commit()


def _one_time_backfill_rental_payments_dec18_to_jun14():
    """One-off: apply MRAhmed's own kept Bajaj rental payment log for rental
    periods 18 Dec 2025 through 14 Jun 2026 as recorded instalments (full or
    partial, matching the log exactly; periods the log shows $0 for are left
    unpaid). Safe to run every deploy: skips entirely once this backfill's own
    marker note is found on any instalment."""
    marker = "Imported from payment log (18 Dec 2025-14 Jun 2026)"
    if RentalInstalment.query.filter_by(note=marker).first():
        return
    amounts = {
        date(2025, 12, 18): 15.00, date(2025, 12, 20): 15.00, date(2025, 12, 22): 15.00,
        date(2025, 12, 24): 15.00, date(2025, 12, 28): 14.00, date(2025, 12, 30): 15.00,
        date(2026, 1, 1): 15.00, date(2026, 1, 3): 15.00, date(2026, 1, 4): 15.00,
        date(2026, 1, 6): 15.00, date(2026, 1, 12): 15.00, date(2026, 1, 14): 15.00,
        date(2026, 1, 17): 15.00, date(2026, 1, 19): 13.00, date(2026, 1, 21): 15.00,
        date(2026, 1, 25): 15.00, date(2026, 1, 27): 10.00, date(2026, 1, 31): 15.00,
        date(2026, 2, 2): 15.00, date(2026, 2, 4): 15.00, date(2026, 2, 12): 15.00,
        date(2026, 2, 14): 15.00, date(2026, 2, 16): 8.00, date(2026, 2, 18): 15.00,
        date(2026, 2, 22): 13.00, date(2026, 2, 26): 13.00, date(2026, 2, 28): 15.00,
        date(2026, 3, 2): 15.00, date(2026, 3, 4): 15.00, date(2026, 3, 12): 13.00,
        date(2026, 3, 14): 13.00, date(2026, 3, 18): 13.00, date(2026, 3, 22): 12.00,
        date(2026, 3, 24): 12.00, date(2026, 3, 26): 12.00, date(2026, 3, 30): 13.00,
        date(2026, 4, 1): 13.00, date(2026, 4, 5): 12.00, date(2026, 4, 9): 12.00,
        date(2026, 4, 11): 12.00, date(2026, 4, 15): 12.00, date(2026, 4, 19): 12.00,
        date(2026, 4, 21): 10.00, date(2026, 4, 27): 12.00, date(2026, 4, 29): 12.00,
        date(2026, 5, 3): 7.00, date(2026, 5, 7): 12.00, date(2026, 5, 11): 10.00,
        date(2026, 5, 13): 12.00, date(2026, 5, 17): 10.00, date(2026, 5, 19): 10.00,
        date(2026, 5, 21): 10.00, date(2026, 5, 23): 10.00, date(2026, 5, 25): 10.00,
        date(2026, 5, 31): 10.00, date(2026, 6, 6): 10.00, date(2026, 6, 8): 10.00,
        date(2026, 6, 14): 10.00,
    }
    for d, amt in amounts.items():
        p = RentalPeriod.query.filter_by(period_start=d).first()
        if p and p.outstanding_amount > 0.01:
            db.session.add(RentalInstalment(
                period_id=p.id, amount=min(amt, p.outstanding_amount),
                paid_date=d, note=marker,
            ))
    db.session.commit()


def _one_time_fix_16dec_double_count():
    """One-off: 16 Dec 2025 was already marked as a $10 partial payment
    directly in the app (MRAhmed had marked payments up to 16 Dec himself
    before the payment-log backfill ran). The nov24_to_dec16 backfill didn't
    know that and topped it up by another $5 to reach the log's listed $15
    full-period amount, double-counting against the already-recorded $10
    partial. Removes that extra $5 backfill entry, restoring the period to
    its correct $10-paid / $5-outstanding state. Only acts when BOTH the
    manually-entered instalment and the backfill's own marker instalment are
    present (a real double-count) — on a fresh database, where the backfill's
    instalment is the only one recorded, it's left alone untouched."""
    marker = "Imported from payment log (24 Nov-16 Dec 2025)"
    p16 = RentalPeriod.query.filter_by(period_start=date(2025, 12, 16)).first()
    if not p16:
        return
    has_other = p16.instalments.filter(
        db.or_(RentalInstalment.note.is_(None), RentalInstalment.note != marker)
    ).first() is not None
    extra = p16.instalments.filter_by(note=marker).first()
    if has_other and extra:
        db.session.delete(extra)
        db.session.commit()


with app.app_context():
    db.create_all()
    _one_time_add_depositor_column()
    _one_time_add_creditor_is_bajaj_column()
    seed_if_empty()
    _one_time_migrate_legacy_payments_to_instalments()
    fix_legacy_joined_dates()
    backfill_rate_history()
    _one_time_realign_rental_schedule_to_pure_cadence()
    _one_time_fix_rental_instalment_paid_dates_after_realign()
    ensure_rental_periods_exist()
    _one_time_backfill_rental_payments_nov24_to_dec16()
    _one_time_backfill_rental_payments_dec18_to_jun14()
    _one_time_fix_16dec_double_count()
    seed_admin_if_empty()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
