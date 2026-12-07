#!/bin/bash
# modo_pointcloud.sh - para o ffmpeg e arranca o driver da Orbbec.
# Só termina com sucesso quando o tópico da point cloud já está a publicar.

DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/camera_common.sh"
SECONDS=0

if ! acquire_switch_lock; then
  emit false pointcloud "troca já em curso"; exit 2
fi

log "a parar tudo o que usa a câmara"
echo switching > "$STATE_DIR/mode"
stop_camera_users

log "a arrancar o driver da câmara"
start_bg camera_driver "${CAMERA_LAUNCH[@]}"
pid=$(cat "$STATE_DIR/camera_driver.pid")

ok=0
deadline=$((SECONDS + POINTCLOUD_START_TIMEOUT))
while [ "$SECONDS" -lt "$deadline" ]; do
  if ! kill -0 "$pid" 2>/dev/null; then
    break                                   # o driver morreu
  fi
  if topic_alive "$POINTCLOUD_TOPIC"; then
    ok=1; break                             # chegou pelo menos uma mensagem
  fi
  sleep 0.5
done

if [ "$ok" -eq 1 ]; then
  echo pointcloud > "$STATE_DIR/mode"
  log "modo point cloud ativo em ${SECONDS}s"
  emit true pointcloud ""
  exit 0
fi

log "falhou; últimas linhas do log do driver:"
tail -n 10 "$STATE_DIR/camera_driver.log" >&2
stop_camera_users
echo error > "$STATE_DIR/mode"
emit false pointcloud "o tópico $POINTCLOUD_TOPIC não publicou"
exit 1
