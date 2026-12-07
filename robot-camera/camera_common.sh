#!/bin/bash
# camera_common.sh - configuração e funções partilhadas pelos scripts de câmara.
# Não se executa diretamente: os outros scripts fazem "source" deste.
# Usa as mesmas variáveis que o start-limo.sh (LIMO_SERVER_IP, LIMO_CAMERA_DEVICE, ...).

ROS_SETUP="${LIMO_ROS_SETUP:-$HOME/limo_ros2_ws/install/setup.bash}"
export ROS_DOMAIN_ID="${ROS_DOMAIN_ID:-2}"
export RMW_IMPLEMENTATION="${RMW_IMPLEMENTATION:-rmw_cyclonedds_cpp}"
export ROS_LOCALHOST_ONLY="${ROS_LOCALHOST_ONLY:-0}"
# shellcheck disable=SC1090
[ -f "$ROS_SETUP" ] && source "$ROS_SETUP"

# ----------------------------- AJUSTAR -----------------------------
SERVER_IP="${LIMO_SERVER_IP:-192.168.1.101}"
RTP_PORT="${LIMO_VIDEO_PORT:-5004}"
VIDEO_DEV="${LIMO_CAMERA_DEVICE:-/dev/video0}"

# Tópico da point cloud (o backend usa o mesmo valor em LIMO_POINTCLOUD_TOPIC).
POINTCLOUD_TOPIC="${LIMO_POINTCLOUD_TOPIC:-/camera/depth/points}"

# Launch do driver da Orbbec. O nome do pacote é um palpite: confirma-o no
# ~/carro.sh.backup do robô e, se for diferente, define-o sem editar este ficheiro:
#   export LIMO_CAMERA_LAUNCH="ros2 launch <pacote> <ficheiro>.py"
read -r -a CAMERA_LAUNCH <<< "${LIMO_CAMERA_LAUNCH:-ros2 launch orbbec_camera dabai.launch.py enable_point_cloud:=true enable_colored_point_cloud:=false depth_fps:=15}"

# Mesmo comando de vídeo que o start-limo.sh já usava.
FFMPEG_CMD=(ffmpeg -nostdin -f v4l2 -input_format mjpeg -video_size 640x480
            -framerate 15 -i "$VIDEO_DEV" -an -c:v copy
            -f rtp "rtp://${SERVER_IP}:${RTP_PORT}")

VIDEO_START_TIMEOUT=15        # segundos à espera de frames do ffmpeg
POINTCLOUD_START_TIMEOUT=40   # segundos à espera do tópico da point cloud
# --------------------------------------------------------------------

STATE_DIR=/tmp/limo_cam
mkdir -p "$STATE_DIR"

log() { echo "[$(date +%H:%M:%S)] $*" >&2; }

# Linha JSON final, lida pelo nó: emit true video ""
emit() {
  printf '{"ok":%s,"mode":"%s","seconds":%d,"error":"%s"}\n' "$1" "$2" "$SECONDS" "$3"
}

# Verdadeiro se o processo existe e não é um "zombie" (já terminou, mas ainda não foi recolhido).
pid_alive() {
  local stat
  stat=$(cat "/proc/$1/stat" 2>/dev/null) || return 1
  stat=${stat##*) }
  [ "${stat%% *}" != "Z" ]
}

# Arranca um processo em segundo plano, num grupo próprio, com pid e log.
# O "9>&-" impede que o processo herde o lock da troca.
start_bg() {
  local name=$1; shift
  : > "$STATE_DIR/$name.log"
  setsid "$@" 9>&- >>"$STATE_DIR/$name.log" 2>&1 < /dev/null &
  echo $! > "$STATE_DIR/$name.pid"
}

# Pára um processo arrancado com start_bg: SIGTERM, espera até 8 s, depois SIGKILL.
# (SIGTERM e não SIGINT: um processo lançado com "&" num script ignora o SIGINT.)
stop_bg() {
  local f="$STATE_DIR/$1.pid" pid
  [ -f "$f" ] || return 0
  pid=$(cat "$f")
  if pid_alive "$pid"; then
    kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null
    for _ in $(seq 1 80); do
      pid_alive "$pid" || break
      sleep 0.1
    done
    if pid_alive "$pid"; then
      kill -KILL -- "-$pid" 2>/dev/null || kill -KILL "$pid" 2>/dev/null
    fi
  fi
  rm -f "$f"
}

# Espera que ninguém esteja a usar a câmara (até 10 s) e dá folga ao USB.
wait_device_free() {
  if command -v fuser >/dev/null 2>&1; then
    for _ in $(seq 1 100); do
      fuser "$VIDEO_DEV" >/dev/null 2>&1 || break
      sleep 0.1
    done
  else
    sleep 3
  fi
  sleep 1
}

# Pára tudo o que usa a câmara (inclui sobras de execuções anteriores).
stop_camera_users() {
  stop_bg ffmpeg
  stop_bg camera_driver
  pkill -TERM -f "orbbec_camera" 2>/dev/null
  pkill -TERM -f "ffmpeg.*${VIDEO_DEV}" 2>/dev/null
  sleep 1
  pkill -KILL -f "orbbec_camera" 2>/dev/null
  pkill -KILL -f "ffmpeg.*${VIDEO_DEV}" 2>/dev/null
  wait_device_free
}

# Sucesso se chegar pelo menos uma mensagem ao tópico.
# Tenta QoS normal e best_effort (muitos drivers de câmara publicam em best_effort).
topic_alive() {
  local t=$1 qos
  for qos in "" "--qos-reliability best_effort"; do
    # shellcheck disable=SC2086
    if timeout 5 ros2 topic echo --no-arr $qos "$t" 2>/dev/null | head -n 1 | grep -q .; then
      return 0
    fi
  done
  return 1
}

# Lock para impedir duas trocas ao mesmo tempo (também por SSH manual).
acquire_switch_lock() {
  exec 9>"$STATE_DIR/switch.lock"
  flock -n 9
}
