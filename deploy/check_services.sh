#!/usr/bin/env bash
# deploy/check_services.sh
#
# What systemd's own Restart=on-failure (see gunicorn.service) does NOT
# catch: a process that's still technically running but has stopped
# actually responding -- hung, deadlocked, out of workers. systemctl
# is-active would still report it as "active" in that case, since the
# process never exited. This script closes that specific gap with a real
# HTTP request, not just a process-table check, and restarts anything it
# finds broken either way (service down OR down-but-not-actually-serving).
#
# Install and schedule with cron (every 5 minutes is plenty -- this is a
# safety net, not the primary recovery mechanism, systemd's own restart
# already handles a clean crash within seconds):
#   sudo cp deploy/check_services.sh /opt/hotwheels_auction/deploy/
#   sudo chmod +x /opt/hotwheels_auction/deploy/check_services.sh
#   sudo crontab -e
#   */5 * * * * /opt/hotwheels_auction/deploy/check_services.sh
#
# (A systemd timer + oneshot service is the more idiomatic pairing with
# the two systemd .service units alongside it, if you'd rather not mix
# cron and systemd on the same box -- cron is what was actually asked for
# here, both work fine.)

set -uo pipefail

LOG_TAG="hotwheels-watchdog"
HEALTH_URL="http://127.0.0.1/"  # hits nginx -> gunicorn -> Django, end to end
HEALTH_TIMEOUT=10

log() {
    logger -t "$LOG_TAG" "$1"
    echo "[$(date -Iseconds)] $1"
}

check_and_restart_service() {
    local service="$1"
    if ! systemctl is-active --quiet "$service"; then
        log "WARNING: $service is not active (systemctl reports it down) -- restarting"
        systemctl restart "$service"
        sleep 2
        if systemctl is-active --quiet "$service"; then
            log "OK: $service restarted successfully"
        else
            log "ERROR: $service still not active after restart -- needs a human"
        fi
    fi
}

check_and_restart_service "nginx"
check_and_restart_service "gunicorn-hotwheels"

# The part systemctl alone can't see: gunicorn "active" but not actually
# answering a real request within a reasonable time.
http_status=$(curl -s -o /dev/null -w "%{http_code}" --max-time "$HEALTH_TIMEOUT" "$HEALTH_URL" || echo "000")
if [ "$http_status" = "000" ] || [ "$http_status" -ge 500 ]; then
    log "WARNING: health check to $HEALTH_URL returned $http_status -- gunicorn looks hung, restarting it"
    systemctl restart gunicorn-hotwheels
    sleep 2
    http_status=$(curl -s -o /dev/null -w "%{http_code}" --max-time "$HEALTH_TIMEOUT" "$HEALTH_URL" || echo "000")
    if [ "$http_status" -ge 200 ] && [ "$http_status" -lt 500 ]; then
        log "OK: gunicorn responding again after restart ($http_status)"
    else
        log "ERROR: still not responding after restart ($http_status) -- needs a human"
    fi
fi
