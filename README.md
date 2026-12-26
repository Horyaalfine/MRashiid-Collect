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
- `ACCESS_CODE` — optional shared access code. If set, visitors must enter it
  to use the app. Leave unset for no login screen.

## Data model
- **Contributor** — name, monthly amount, phone/notes, active flag.
- **Payment** — one row per contributor per month/year, amount due, paid flag.
- **Expense** — date, description, category, amount.

On first run against an empty database the app seeds the six contributors and
2025 history from the original spreadsheet, so the figures match what you
already had.
