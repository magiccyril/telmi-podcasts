#!/bin/sh
# Lance update.py une fois par nuit, à TELMI_HOUR (heure de TZ), dans le conteneur de Harbour.
# Chaque nuit a son journal dans $TELMI_DATA/logs/ (le futur backoffice les lira).
# Pour une mise à jour tout de suite : docker exec telmi-podcasts python3 update.py
set -u
umask 002  # journaux modifiables par le groupe media, comme les fichiers d'update.py

HOUR="${TELMI_HOUR:-05:00}"
LOGS="${TELMI_DATA:-/data}/logs"
KEEP_DAYS="${TELMI_LOG_DAYS:-90}"

echo "telmi : mise à jour chaque nuit à $HOUR ($TZ), journaux dans $LOGS"
while true; do
  now=$(date +%s)
  next=$(date -d "today $HOUR" +%s)
  [ "$next" -le "$now" ] && next=$(date -d "tomorrow $HOUR" +%s)
  echo "prochaine mise à jour : $(date -d "@$next" '+%Y-%m-%d %H:%M')"
  sleep $((next - now))

  # Le partage NFS peut être absent (NAS éteint) : update.py s'arrête alors de lui-même,
  # mais sans dossier de journaux on ne pourrait même pas l'écrire
  if mkdir -p "$LOGS" 2>/dev/null; then
    log="$LOGS/update-$(date +%F).log"
    echo "mise à jour → $log"
    python3 update.py >>"$log" 2>&1
    echo "terminée (code $?)"
    find "$LOGS" -name 'update-*.log' -mtime +"$KEEP_DAYS" -delete
  else
    echo "dossier de données inaccessible ($LOGS), nuit sautée"
  fi
done
