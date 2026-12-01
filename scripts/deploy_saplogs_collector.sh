>>#!/bin/bash
# Runs ON the SAP host (r3server) as root, via `az vm run-command`.
# Expects env var PAYLOAD = base64 tar.gz containing saplogs/sap_log_metrics.py, sap-log-metrics.service, sap-log-metrics.timer
# Installs the collector, starts the timer, runs it once, checks the metrics file and rolls back on failure.
set -u
STAGE=/tmp/saplogs-stage
BIN=/usr/local/bin/sap_log_metrics.py
SVC=/etc/systemd/system/sap-log-metrics.service
TMR=/etc/systemd/system/sap-log-metrics.timer
PROM=/var/lib/node_exporter/textfile/sap_logs.prom
BACKUP=/var/backups/config-deploy/saplogs-$(date +%Y%m%d%H%M%S)

rm -rf "$STAGE"; mkdir -p "$STAGE" "$BACKUP"
echo "$PAYLOAD" | base64 -d | tar xz -C "$STAGE" || { echo "Could not unpack payload"; echo "DEPLOY_RESULT=FAIL"; exit 1; }
for f in sap_log_metrics.py sap-log-metrics.service sap-log-metrics.timer; do
  [ -f "$STAGE/saplogs/$f" ] || { echo "payload incomplete: $f"; echo "DEPLOY_RESULT=FAIL"; exit 1; }
done

if cmp -s "$STAGE/saplogs/sap_log_metrics.py" "$BIN" && cmp -s "$STAGE/saplogs/sap-log-metrics.service" "$SVC" \
   && cmp -s "$STAGE/saplogs/sap-log-metrics.timer" "$TMR" && systemctl is-active --quiet sap-log-metrics.timer; then
  echo "[saplogs] unchanged and running - nothing to do"; echo "DEPLOY_RESULT=OK"; exit 0
fi

python3 -m py_compile "$STAGE/saplogs/sap_log_metrics.py" || { echo "python syntax check failed"; echo "DEPLOY_RESULT=FAIL"; exit 1; }
for f in "$BIN" "$SVC" "$TMR"; do [ -f "$f" ] && cp -a "$f" "$BACKUP/"; done

install -m 0755 "$STAGE/saplogs/sap_log_metrics.py" "$BIN"
install -m 0644 "$STAGE/saplogs/sap-log-metrics.service" "$SVC"
install -m 0644 "$STAGE/saplogs/sap-log-metrics.timer" "$TMR"
mkdir -p /var/lib/node_exporter/textfile /var/lib/sap-log-metrics
systemctl daemon-reload
systemctl enable --now sap-log-metrics.timer
rm -f "$PROM"
systemctl start sap-log-metrics.service
sleep 3

if [ -s "$PROM" ] && grep -q '^sap_log_collector_last_success_timestamp_seconds' "$PROM"; then
  echo "[saplogs] OK - metrics file written"
  grep -E '^(sap_log_source_ok|sap_log_parse_ok|sap_backup_last_return_code)' "$PROM" | head -12
  echo "DEPLOY_RESULT=OK"
else
  echo "[saplogs] collector did not write metrics - last log lines:"
  journalctl -u sap-log-metrics.service -n 20 --no-pager || true
  echo "[saplogs] ROLLING BACK"
  if [ -f "$BACKUP/sap_log_metrics.py" ]; then
    install -m 0755 "$BACKUP/sap_log_metrics.py" "$BIN"
    [ -f "$BACKUP/sap-log-metrics.service" ] && install -m 0644 "$BACKUP/sap-log-metrics.service" "$SVC"
    [ -f "$BACKUP/sap-log-metrics.timer" ] && install -m 0644 "$BACKUP/sap-log-metrics.timer" "$TMR"
    systemctl daemon-reload; systemctl restart sap-log-metrics.timer || true
  else
    systemctl disable --now sap-log-metrics.timer >/dev/null 2>&1 || true
    rm -f "$BIN" "$SVC" "$TMR"; systemctl daemon-reload
  fi
  echo "DEPLOY_RESULT=FAIL"; exit 1
fi
