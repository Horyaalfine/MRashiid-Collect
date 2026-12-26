import os
from datetime import date, datetime
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for, session, flash, jsonify
)
from sqlalchemy import extract

from calendar import monthrange

from models import db, Contributor, Payment, Expense, MONTH_NAMES, VehicleIncome, VehicleExpense, FixedAsset

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

db_url = os.environ.get("DATABASE_URL", "sqlite:///local.db")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = db_url
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}

db.init_app(app)

ACCESS_CODE = os.environ.get("ACCESS_CODE")  # if set, app requires this code to log in
app.config["ACCESS_CODE"] = ACCESS_CODE


# ---------------------------------------------------------------- auth -----
def login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if ACCESS_CODE and not session.get("authed"):
            return redirect(url_for("login", next=request.path))
        return f(*args, **kwargs)
    return wrapped


@app.route("/login", methods=["GET", "POST"])
def login():
    if not ACCESS_CODE:
        session["authed"] = True
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        if request.form.get("code") == ACCESS_CODE:
            session["authed"] = True
            nxt = request.args.get("next") or url_for("dashboard")
            return redirect(nxt)
        flash("Incorrect access code.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ------------------------------------------------------------- helpers -----
def get_or_create_payment(contributor, year, month):
    p = contributor.payment_for(year, month)
    if not p:
        p = Payment(
            contributor_id=contributor.id,
            year=year,
            month=month,
            amount=contributor.monthly_amount,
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
        for m in range(1, 13):
            if not c.payment_for(year, m):
                db.session.add(Payment(
                    contributor_id=c.id, year=year, month=m,
                    amount=c.monthly_amount, paid=False,
                ))
                changed = True
    if changed:
        db.session.commit()


def available_years():
    years = set(r[0] for r in db.session.query(Payment.year).distinct())
    years.add(date.today().year)
    return sorted(years, reverse=True)


# -------------------------------------------------------------- views ------
@app.route("/")
@login_required
def dashboard():
    today = date.today()
    year, month = today.year, today.month
    ensure_payments_exist(year)

    contributors = Contributor.query.filter_by(active=True).order_by(Contributor.name).all()
    rows = []
    expected_total = 0.0
    collected_total = 0.0
    for c in contributors:
        p = c.payment_for(year, month)
        due = float(p.amount) if p else float(c.monthly_amount)
        paid = bool(p and p.paid)
        expected_total += due
        if paid:
            collected_total += due
        rows.append({"contributor": c, "payment": p, "due": due, "paid": paid})

    year_expected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
        .filter(Payment.year == year).scalar() or 0
    year_collected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
        .filter(Payment.year == year, Payment.paid.is_(True)).scalar() or 0
    year_expenses = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)) \
        .filter(extract("year", Expense.date) == year).scalar() or 0

    all_time_collected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
        .filter(Payment.paid.is_(True)).scalar() or 0
    all_time_expenses = db.session.query(db.func.coalesce(db.func.sum(Expense.amount), 0)).scalar() or 0
    balance = float(all_time_collected) - float(all_time_expenses)

    recent_expenses = Expense.query.order_by(Expense.date.desc(), Expense.id.desc()).limit(5).all()

    return render_template(
        "dashboard.html",
        rows=rows, year=year, month=month, month_name=MONTH_NAMES[month - 1],
        expected_total=expected_total, collected_total=collected_total,
        year_expected=float(year_expected), year_collected=float(year_collected),
        year_expenses=float(year_expenses), balance=balance,
        recent_expenses=recent_expenses,
        contributor_count=len(contributors),
    )


@app.route("/payments/toggle/<int:contributor_id>/<int:year>/<int:month>", methods=["POST"])
@login_required
def toggle_payment(contributor_id, year, month):
    c = Contributor.query.get_or_404(contributor_id)
    p = get_or_create_payment(c, year, month)
    p.paid = not p.paid
    p.paid_on = date.today() if p.paid else None
    db.session.commit()
    if request.headers.get("X-Requested-With") == "fetch":
        return jsonify({"paid": p.paid})
    nxt = request.form.get("next") or url_for("payments", year=year, month=month)
    return redirect(nxt)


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
        rows.append({"contributor": c, "payment": p})

    return render_template(
        "payments.html", rows=rows, year=year, month=month,
        month_name=MONTH_NAMES[month - 1], years=available_years(), months=list(enumerate(MONTH_NAMES, start=1)),
    )


@app.route("/contributors")
@login_required
def contributors():
    people = Contributor.query.order_by(Contributor.active.desc(), Contributor.name).all()
    return render_template("contributors.html", people=people)


@app.route("/contributors/add", methods=["POST"])
@login_required
def add_contributor():
    name = request.form.get("name", "").strip()
    amount = request.form.get("monthly_amount", "0").strip() or "0"
    phone = request.form.get("phone", "").strip()
    notes = request.form.get("notes", "").strip()
    if not name:
        flash("Name is required.", "danger")
        return redirect(url_for("contributors"))
    c = Contributor(name=name, monthly_amount=float(amount), phone=phone, notes=notes)
    db.session.add(c)
    db.session.commit()

    # backfill payment rows for the current year so they show immediately
    ensure_payments_exist(date.today().year)
    flash(f"Added {name}.", "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/edit", methods=["POST"])
@login_required
def edit_contributor(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    c.name = request.form.get("name", c.name).strip()
    amount = request.form.get("monthly_amount")
    if amount:
        c.monthly_amount = float(amount)
    c.phone = request.form.get("phone", "").strip()
    c.notes = request.form.get("notes", "").strip()
    db.session.commit()
    flash(f"Updated {c.name}.", "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/toggle_active", methods=["POST"])
@login_required
def toggle_contributor_active(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    c.active = not c.active
    db.session.commit()
    flash(("Reactivated " if c.active else "Made inactive: ") + c.name, "success")
    return redirect(url_for("contributors"))


@app.route("/contributors/<int:contributor_id>/delete", methods=["POST"])
@login_required
def delete_contributor(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    name = c.name
    db.session.delete(c)
    db.session.commit()
    flash(f"Deleted {name} and all their payment records.", "success")
    return redirect(url_for("contributors"))


@app.route("/statement/<int:contributor_id>")
@login_required
def statement(contributor_id):
    c = Contributor.query.get_or_404(contributor_id)
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    ensure_payments_exist(year)

    rows = []
    for m in range(1, 13):
        p = c.payment_for(year, m)
        rows.append({
            "month": m, "month_name": MONTH_NAMES[m - 1],
            "payment": p,
            "due": float(p.amount) if p else float(c.monthly_amount),
            "paid": bool(p and p.paid),
            "paid_on": p.paid_on if p else None,
        })

    total_due = sum(r["due"] for r in rows)
    total_paid = sum(r["due"] for r in rows if r["paid"])
    total_outstanding = total_due - total_paid

    lifetime_paid = c.total_paid()
    lifetime_due = c.total_expected()

    return render_template(
        "statement.html", c=c, rows=rows, year=year, years=available_years(),
        total_due=total_due, total_paid=total_paid, total_outstanding=total_outstanding,
        lifetime_paid=lifetime_paid, lifetime_due=lifetime_due,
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


@app.route("/expenses/add", methods=["POST"])
@login_required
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
    db.session.commit()
    flash("Expense added.", "success")
    return redirect(url_for("expenses"))


@app.route("/expenses/<int:expense_id>/delete", methods=["POST"])
@login_required
def delete_expense(expense_id):
    e = Expense.query.get_or_404(expense_id)
    db.session.delete(e)
    db.session.commit()
    flash("Expense deleted.", "success")
    return redirect(url_for("expenses"))


@app.route("/reports")
@login_required
def reports():
    today = date.today()
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", type=int)  # optional
    ensure_payments_exist(year)

    # Monthly breakdown for the year
    monthly = []
    for m in range(1, 13):
        expected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
            .filter(Payment.year == year, Payment.month == m).scalar() or 0
        collected = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)) \
            .filter(Payment.year == year, Payment.month == m, Payment.paid.is_(True)).scalar() or 0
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

    # Per-contributor breakdown, optionally for a single month
    contributors = Contributor.query.order_by(Contributor.name).all()
    per_contributor = []
    for c in contributors:
        if month:
            p = c.payment_for(year, month)
            due = float(p.amount) if p else float(c.monthly_amount)
            paid = bool(p and p.paid)
            per_contributor.append({"name": c.name, "due": due, "paid_amount": due if paid else 0,
                                     "outstanding": 0 if paid else due, "status": "Paid" if paid else "Unpaid"})
        else:
            due = c.total_expected(year)
            paid_amt = c.total_paid(year)
            per_contributor.append({"name": c.name, "due": due, "paid_amount": paid_amt,
                                     "outstanding": due - paid_amt,
                                     "status": "Paid up" if due - paid_amt <= 0.0001 else "Outstanding"})

    return render_template(
        "reports.html", year=year, month=month, years=available_years(),
        months=list(enumerate(MONTH_NAMES, start=1)),
        monthly=monthly, year_expected=year_expected, year_collected=year_collected,
        year_expenses=year_expenses, year_net=year_collected - year_expenses,
        per_contributor=per_contributor,
    )


# -------------------------------------------------------------- Bajaj ------
def _vehicle_totals(start, end):
    """Income/expense totals for VehicleIncome/VehicleExpense between two dates (inclusive)."""
    income = db.session.query(db.func.coalesce(db.func.sum(VehicleIncome.amount), 0)) \
        .filter(VehicleIncome.date >= start, VehicleIncome.date <= end).scalar() or 0
    expense = db.session.query(db.func.coalesce(db.func.sum(VehicleExpense.amount), 0)) \
        .filter(VehicleExpense.date >= start, VehicleExpense.date <= end).scalar() or 0
    return float(income), float(expense)


def _vehicle_years():
    years = set()
    for model in (VehicleIncome, VehicleExpense):
        years |= {r[0] for r in db.session.query(extract("year", model.date)).distinct()}
    years.add(date.today().year)
    return sorted({int(y) for y in years}, reverse=True)


@app.route("/bajaj")
@login_required
def bajaj_dashboard():
    today = date.today()
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)

    day_income, day_expense = _vehicle_totals(today, today)
    month_income, month_expense = _vehicle_totals(month_start, today)
    year_income, year_expense = _vehicle_totals(year_start, today)

    all_time_income = db.session.query(db.func.coalesce(db.func.sum(VehicleIncome.amount), 0)).scalar() or 0
    all_time_expense = db.session.query(db.func.coalesce(db.func.sum(VehicleExpense.amount), 0)).scalar() or 0
    total_assets = db.session.query(db.func.coalesce(db.func.sum(FixedAsset.cost), 0)).scalar() or 0

    recent_income = VehicleIncome.query.order_by(VehicleIncome.date.desc(), VehicleIncome.id.desc()).limit(8).all()
    recent_expenses = VehicleExpense.query.order_by(VehicleExpense.date.desc(), VehicleExpense.id.desc()).limit(8).all()
    assets = FixedAsset.query.order_by(FixedAsset.purchase_date.desc()).all()

    return render_template(
        "bajaj_dashboard.html", today=today,
        day_income=day_income, day_expense=day_expense, day_net=day_income - day_expense,
        month_income=month_income, month_expense=month_expense, month_net=month_income - month_expense,
        year_income=year_income, year_expense=year_expense, year_net=year_income - year_expense,
        lifetime_net=float(all_time_income) - float(all_time_expense),
        total_assets=float(total_assets),
        recent_income=recent_income, recent_expenses=recent_expenses, assets=assets,
    )


@app.route("/bajaj/income/add", methods=["POST"])
@login_required
def add_vehicle_income():
    try:
        d = datetime.strptime(request.form.get("date"), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        d = date.today()
    amount = request.form.get("amount", "0").strip() or "0"
    description = request.form.get("description", "").strip()
    db.session.add(VehicleIncome(date=d, amount=float(amount), description=description))
    db.session.commit()
    flash("Bajaj income recorded.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/income/<int:income_id>/delete", methods=["POST"])
@login_required
def delete_vehicle_income(income_id):
    i = VehicleIncome.query.get_or_404(income_id)
    db.session.delete(i)
    db.session.commit()
    flash("Income entry deleted.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/expenses/add", methods=["POST"])
@login_required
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
    db.session.commit()
    flash("Bajaj expense recorded.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/expenses/<int:expense_id>/delete", methods=["POST"])
@login_required
def delete_vehicle_expense(expense_id):
    e = VehicleExpense.query.get_or_404(expense_id)
    db.session.delete(e)
    db.session.commit()
    flash("Expense entry deleted.", "success")
    return redirect(request.form.get("next") or url_for("bajaj_dashboard"))


@app.route("/bajaj/assets/add", methods=["POST"])
@login_required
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
    db.session.commit()
    flash(f"Added fixed asset: {name}.", "success")
    return redirect(url_for("bajaj_dashboard"))


@app.route("/bajaj/assets/<int:asset_id>/delete", methods=["POST"])
@login_required
def delete_fixed_asset(asset_id):
    a = FixedAsset.query.get_or_404(asset_id)
    db.session.delete(a)
    db.session.commit()
    flash(f"Deleted asset: {a.name}.", "success")
    return redirect(url_for("bajaj_dashboard"))


@app.route("/bajaj/reports")
@login_required
def bajaj_reports():
    today = date.today()
    period = request.args.get("period", "month")  # day | month | year
    year = request.args.get("year", today.year, type=int)
    month = request.args.get("month", today.month, type=int)
    day_str = request.args.get("day", today.isoformat())
    try:
        day = datetime.strptime(day_str, "%Y-%m-%d").date()
    except ValueError:
        day = today

    rows = []
    income_items = []
    expense_items = []

    if period == "day":
        income, expense = _vehicle_totals(day, day)
        income_items = VehicleIncome.query.filter_by(date=day).order_by(VehicleIncome.id).all()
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

    return render_template(
        "bajaj_reports.html", period=period, year=year, month=month, day=day,
        years=_vehicle_years(), months=list(enumerate(MONTH_NAMES, start=1)),
        rows=rows, income_items=income_items, expense_items=expense_items,
        total_income=total_income, total_expense=total_expense, net=total_income - total_expense,
    )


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


with app.app_context():
    db.create_all()
    seed_if_empty()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
