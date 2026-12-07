#!/bin/bash
# modo_video.sh - para o driver da Orbbec e arranca o stream de vídeo (ffmpeg -> RTP).
# Só termina com sucesso quando o ffmpeg já está a produzir frames.

DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/camera_common.sh"
SECONDS=0

if ! acquire_switch_lock; then
  emit false video "troca já em curso"; exit 2
fi

log "a parar tudo o que usa a câmara"
echo switching > "$STATE_DIR/mode"
stop_camera_users

log "a arrancar ffmpeg"
start_bg ffmpeg "${FFMPEG_CMD[@]}"
pid=$(cat "$STATE_DIR/ffmpeg.pid")

ok=0
for _ in $(seq 1 $((VIDEO_START_TIMEOUT * 10))); do
  if ! kill -0 "$pid" 2>/dev/null; then
    break                                   # o ffmpeg morreu
  fi
  if grep -aq "frame=" "$STATE_DIR/ffmpeg.log"; then
    ok=1; break                             # já está a enviar frames
  fi
  sleep 0.1
done

if [ "$ok" -eq 1 ]; then
  echo video > "$STATE_DIR/mode"
  log "modo vídeo ativo em ${SECONDS}s"
  emit true video ""
  exit 0
fi

log "falhou; últimas linhas do log do ffmpeg:"
tail -n 5 "$STATE_DIR/ffmpeg.log" >&2
stop_camera_users
echo error > "$STATE_DIR/mode"
emit false video "ffmpeg não produziu frames"
exit 1
