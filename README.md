# 3DPMS

3DPMS is a Flask + SQLite application for managing a 3D printing side hustle, with a public
customer-facing site and a login-protected internal dashboard.

## Site structure
- `/` — public site: home, about, contact, order form, and order tracking. No login required.
- `/dash/...` — internal dashboard (quotes, invoices, clients, jobs, filament, settings). Requires login.

## First-time setup
There is no public sign-up page. Create the first dashboard account with:
```bash
# Docker
docker compose exec web flask create-admin

# Manual / venv
. .venv/bin/activate
export FLASK_APP=run.py
flask create-admin
```
This prompts for a username, email, and password. Additional users can be added later from
the dashboard under Settings → Users, or by running the command again.

## Deploy with Docker Compose
```bash
cp .env.example .env
# edit .env and set SECRET_KEY — generate one with:
#   python3 -c "import secrets; print(secrets.token_hex(32))"

docker compose up -d --build
docker compose exec web flask create-admin
```
The app is then available at `http://localhost:8000` (public site at `/`, dashboard at `/dash`).

By default this uses SQLite, with the database and all uploaded files (logos, signed quotes,
order attachments) stored under `./data/` on the host — back that folder up as a whole. To use
Postgres instead, uncomment the `db` service in `docker-compose.yml` and set `DATABASE_URL` in
`.env`; `psycopg2` is already installed either way.

Put this behind a reverse proxy (Caddy, Cloudflare Tunnel, nginx, etc.) for TLS — the container
itself only serves plain HTTP on port 8000.

## Backups
`flask backup` writes a timestamped zip (`3dpms-backup-YYYYMMDD-HHMMSS.zip`, UTC) containing a
consistent copy of the SQLite database (made with SQLite's online backup API, safe while the app
is running) plus all uploaded files, then deletes all but the newest backups (14 by default —
change it under Settings → Data Export, or pass `--keep N`). Zips go to `BACKUP_DIR`, which
defaults to `instance/backups` (`./data/instance/backups` with Docker). The same page shows the
last backup time, a **Back up now** button and download links.

The app has no built-in scheduler, so run it nightly from the host's crontab, e.g. at 2:30am:
```cron
30 2 * * * cd /path/to/3dpms && docker compose exec -T web flask backup >> data/backup.log 2>&1
```
Copy the backups off the machine too (NAS, cloud sync). Encrypted settings stay encrypted inside
the backup, so keep your `.env` (`SECRET_KEY` / `FIELD_ENCRYPTION_KEY`) somewhere safe as well —
a restore needs the same keys. To restore: stop the app, replace `instance/app.db` with the zip's
`app.db`, and copy `uploads/` → `app/uploads/` and `static_uploads/` → `app/static/uploads/`.
Built-in backups cover SQLite only; with Postgres use `pg_dump`.

## Run locally without Docker
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python run.py
```

## Features
- Public order form with model upload / design-request flow, order tracking by job number
  (verified by email or phone)
- Optional Cloudflare Turnstile bot protection on login, the order form, contact form, and
  order tracking — configure under Settings → Security; forms work normally if left blank
- Business settings and branding, with a customer-facing About/Contact page
- Filament library with cost and charge pricing
- Quotes and invoices with PDF export, per-payment-method surcharges, optional hidden markup,
  quote versioning, and a secure signed-quote upload link sent by email
- Customizable HTML email templates for quotes and invoices
- Customer order-status email notifications, opt-in from the order form, quote upload page,
  or manually per-invoice
- Client tracking and a jobs board
- Live status from Bambu Lab printers over the LAN (progress, ETA, temperatures) on the
  Printers page and the customer tracking page, optionally moving the printer's job to
  Printing / Post-Processing automatically. Set the printer's IP, serial and LAN access code
  under Printers > edit, then run `flask printers-watch` as a separate long-running process
  (see the commented `printer-watch` service in docker-compose.yml) — or just use
  "Refresh now". The machine running it must reach the printer on port 8883.

## Test
```bash
. .venv/bin/activate
python -m pytest -q
```

