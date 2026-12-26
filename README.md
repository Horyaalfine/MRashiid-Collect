# Mrashiid Collection

Mobile-friendly Flask app to manage a monthly group collection: per-member monthly
amounts, mark payments paid/unpaid, detailed per-member statements, an expenses
log, and reports by month/year.

## Stack
Flask + SQLAlchemy + PostgreSQL, deployed on Railway.

## Local development
```bash
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
python app.py
```
Runs at http://localhost:5000 using a local SQLite file (`local.db`) when
`DATABASE_URL` isn't set.

## Environment variables
- `DATABASE_URL` — set automatically by Railway's Postgres plugin.
- `SECRET_KEY` — Flask session secret (set a random string in production).
- `ADMIN_PASSWORD` — optional. Sets the first admin account's password on the
  very first run. If omitted, a random password is generated and printed once
  to the deploy logs; either way you're asked to change it on first login.

## Users & roles
Every page requires login. Roles:
- **admin** — full access, plus the Users page to create accounts, change
  roles, reset passwords, and deactivate/delete users.
- **staff** — can mark payments, add/edit contributors, record expenses, and
  manage the Bajaj income/expenses/assets, but can't manage users.
- **viewer** — read-only: dashboard, statements, and reports.

The first admin account is username `admin`; find its password in the deploy
logs on first boot (or set `ADMIN_PASSWORD` beforehand). New users created via
the Users page are forced to change their password on first login.

## Data model
- **User** — username, password hash, role, active flag.
- **Contributor** — name, monthly amount, phone/notes, active flag.
- **Payment** — one row per contributor per month/year, amount due, paid flag.
- **Expense** — date, description, category, amount (group running costs).
- **VehicleIncome / VehicleExpense** — daily Bajaj income and running costs.
- **FixedAsset** — capital assets (e.g. the Bajaj itself), cost and purchase date.

On first run against an empty database the app seeds the six contributors and
2025 history from the original spreadsheet, the Bajaj's $2,340 cost as a fixed
asset, and the first admin account — so the figures match what you already had.
