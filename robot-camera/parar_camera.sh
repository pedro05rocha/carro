#!/bin/bash
# parar_camera.sh - pára tudo o que usa a câmara (ffmpeg e driver da Orbbec) e apaga o estado.
DIR="$(cd "$(dirname "$0")" && pwd)"
source "$DIR/camera_common.sh"
log "a parar a câmara"
stop_camera_users
rm -f "$STATE_DIR/mode"
