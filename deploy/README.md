# Deploying to a self-managed Linux box (EC2 or similar)

This directory is for a self-managed server (EC2 + your own nginx/gunicorn/systemd) as
an alternative to the fully-managed `render.yaml` Blueprint at the repo root. Pick one
approach, not both, for a given deployment.

## What's in here

- **`gunicorn.service`** — systemd unit running the Django app via gunicorn, bound to a
  Unix socket. `Restart=on-failure` is what actually gives you "automatically restarts
  if it goes down" — that's systemd's own job, not a script polling on a schedule.
- **`nginx.conf`** — reverse-proxies to that socket, serves `/static/` and `/media/`
  directly (only relevant for `/media/` if not using R2 — see `STORAGES["default"]` in
  `settings.py`).
- **`check_services.sh`** — a real watchdog, but for a *different* failure mode than
  systemd's own restart already covers: a process that's still "active" per `systemctl`
  but has actually hung and stopped responding to requests. Checks both services'
  systemd status **and** makes a real HTTP request end-to-end (nginx → gunicorn →
  Django) to catch that case specifically. Meant for cron, every 5 minutes — a safety
  net, not the primary recovery path.

## First-time setup, in order

```bash
sudo useradd --system --home /opt/hotwheels_auction --shell /usr/sbin/nologin hotwheels
sudo git clone <this repo> /opt/hotwheels_auction
cd /opt/hotwheels_auction
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # fill in real values -- see .env.example's own comments
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput
sudo chown -R hotwheels:www-data /opt/hotwheels_auction

sudo cp deploy/gunicorn.service /etc/systemd/system/gunicorn-hotwheels.service
sudo systemctl daemon-reload
sudo systemctl enable --now gunicorn-hotwheels

sudo cp deploy/nginx.conf /etc/nginx/sites-available/hotwheels-auction
sudo ln -s /etc/nginx/sites-available/hotwheels-auction /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d example.com -d www.example.com   # real TLS, then set DJANGO_SECURE=True

sudo cp deploy/check_services.sh /opt/hotwheels_auction/deploy/
sudo chmod +x /opt/hotwheels_auction/deploy/check_services.sh
sudo crontab -e
# add: */5 * * * * /opt/hotwheels_auction/deploy/check_services.sh
```

## The three per-minute jobs + the daily one

These are Django management commands, not systemd/nginx concerns — same commands
`render.yaml` already wires up as Cron Jobs there. On a self-managed box, add them to
`hotwheels`'s own crontab (`sudo -u hotwheels crontab -e`):

```cron
* * * * * cd /opt/hotwheels_auction && .venv/bin/python manage.py close_expired_listings
* * * * * cd /opt/hotwheels_auction && .venv/bin/python manage.py expire_unpaid_wins
* * * * * cd /opt/hotwheels_auction && .venv/bin/python manage.py release_pending_payouts
0 3 * * * cd /opt/hotwheels_auction && .venv/bin/python manage.py compress_old_media
```

## Deploying an update

```bash
cd /opt/hotwheels_auction
git pull
.venv/bin/pip install -r requirements.txt
.venv/bin/python manage.py migrate
.venv/bin/python manage.py collectstatic --noinput
sudo systemctl restart gunicorn-hotwheels
```
