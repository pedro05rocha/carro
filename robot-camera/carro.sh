#!/bin/bash
# Uso:
#   ~/carro.sh --setup
#   ~/carro.sh --robot-ip IP [--server-ip IP]
#   ~/carro.sh --stop

ROBOT_IP=""
SERVER_IP="192.168.1.101"
VIDEO_PORT=""
REQUESTED_VIDEO_PORT=""
API_PORT="8000"
ROS_SETUP="${LIMO_ROS_SETUP:-$HOME/limo_ros2_ws/install/setup.bash}"
LOGS="$HOME/carro_logs"
RESET_DST="/usr/local/sbin/usb_reset_camera.sh"
MODE_PY="$HOME/camera_mode.py"
ENV_FILE="$HOME/.carro.env"

mkdir -p "$LOGS"


is_running() {
    local state
    [[ -r "/proc/$1/status" ]] || return 1
    state=$(awk '/^State:/{print $2}' "/proc/$1/status")
    [[ "$state" != "Z" && "$state" != "X" ]]
}

stop_pid() {
    local pid="$1" wait_s="$2" label="$3"
    local pgid

    is_running "$pid" || return 0

    echo "A parar $label (PID $pid)..."

    pgid=$(ps -o pgid= -p "$pid" 2>/dev/null | tr -d ' ')

    if [[ "$pgid" == "$pid" ]]; then
        kill -INT -- "-$pid" 2>/dev/null
    else
        kill -INT "$pid" 2>/dev/null
    fi

    for ((i=0; i<wait_s; i++)); do
        is_running "$pid" || {
            echo "$label terminou."
            return 0
        }
        sleep 1
    done

    if is_running "$pid"; then
        echo "A tentar SIGTERM em $label..."
        if [[ "$pgid" == "$pid" ]]; then
            kill -TERM -- "-$pid" 2>/dev/null
        else
            kill -TERM "$pid" 2>/dev/null
        fi

        for ((i=0; i<5; i++)); do
            is_running "$pid" || {
                echo "$label terminou."
                return 0
            }
            sleep 1
        done
    fi

    if is_running "$pid"; then
        echo "AVISO: $label continua ativo (PID $pid)."
    fi
}

stop_one() {
    local name="$1" wait_s="$2"
    local pidfile="$LOGS/$name.pid"
    local pid pattern

    case "$name" in
        limo) pattern="limo_start.launch.py" ;;
        rosbridge) pattern="rosbridge_websocket" ;;
        *) return 1 ;;
    esac

    [[ -f "$pidfile" ]] || return 0
    pid=$(cat "$pidfile" 2>/dev/null)

    if [[ "$pid" =~ ^[0-9]+$ ]] && [[ -r "/proc/$pid/cmdline" ]]; then
        if tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q "$pattern"; then
            stop_pid "$pid" "$wait_s" "$name"
        else
            echo "PID antigo de $name ignorado."
        fi
    fi

    rm -f "$pidfile"
}

stop_matching() {
    local pattern="$1" label="$2" wait_s="$3"
    local pid

    while read -r pid; do
        [[ "$pid" =~ ^[0-9]+$ ]] || continue
        stop_pid "$pid" "$wait_s" "$label"
    done < <(pgrep -f "$pattern" 2>/dev/null || true)
}

stop_camera_mode() {
    local pid
    pid=$(pgrep -f "^python3 $MODE_PY$" | head -n 1)

    if [[ -n "$pid" ]]; then
        stop_pid "$pid" 40 "gestor da camara"
    else
        echo "Gestor da camara ja estava parado."
    fi

    rm -f "$LOGS/camera_mode.pid" "$LOGS/camera.pid"

    stop_matching '^ffmpeg .*rtp://[^ ]+:[0-9]+([[:space:]]|$)' "FFmpeg" 5
    stop_matching 'orbbec_camera_node' "driver Orbbec" 5
}

stop_rosbridge_port() {
    local pid
    local pids

    pids=$(ss -H -ltnp 'sport = :9090' 2>/dev/null |
        grep -o 'pid=[0-9]*' | cut -d= -f2 | sort -u)

    for pid in $pids; do
        if [[ -r "/proc/$pid/cmdline" ]] &&
           tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q 'rosbridge_websocket'; then
            stop_pid "$pid" 5 "Rosbridge na porta 9090"
        fi
    done
}

stop_all() {
    echo "===== A PARAR CAMARA ====="
    stop_camera_mode

    echo
    echo "===== A PARAR LIMO ====="
    stop_one limo 20
    stop_matching 'limo_base|ydlidar_ros2_driver_node' "driver LIMO/LiDAR" 5

    echo
    echo "===== A PARAR ROSBRIDGE ====="
    stop_one rosbridge 10
    stop_matching 'rosbridge_websocket' "Rosbridge" 5
    stop_rosbridge_port

    echo
    echo "===== VERIFICACAO ====="
    if pgrep -af 'limo_start|limo_base|ydlidar_ros2_driver|rosbridge|orbbec_camera|camera_mode|ffmpeg' ; then
        echo "AVISO: ainda existem processos relacionados. Verificar acima."
    else
        echo "Todos os processos do carro estao parados."
    fi
}

setup() {
    echo "A instalar o reset USB (pede a palavra-passe sudo)..."
    sudo tee "$RESET_DST" > /dev/null <<'EOF'
#!/bin/bash
for d in /sys/bus/usb/devices/*; do
  [ -f "$d/idVendor" ] || continue
  [ "$(cat "$d/idVendor")" = "2bc5" ] || continue
  echo 0 > "$d/authorized"
done
sleep 3
for d in /sys/bus/usb/devices/*; do
  [ -f "$d/idVendor" ] || continue
  [ "$(cat "$d/idVendor")" = "2bc5" ] || continue
  echo 1 > "$d/authorized"
done
sleep 3
EOF
    sudo chown root:root "$RESET_DST"
    sudo chmod 755 "$RESET_DST"
    echo "$USER ALL=(root) NOPASSWD: $RESET_DST" | sudo tee /etc/sudoers.d/usb-reset > /dev/null
    sudo chmod 440 /etc/sudoers.d/usb-reset
    if ! sudo visudo -cf /etc/sudoers.d/usb-reset > /dev/null; then
        sudo rm -f /etc/sudoers.d/usb-reset
        echo "Erro: o ficheiro sudoers era invalido e foi removido."
        exit 1
    fi
    echo "Setup concluido."
    exit 0
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --setup) setup ;;
        --stop) stop_all; echo "Parado."; exit 0 ;;
        --robot-ip)
            [[ -n "${2:-}" ]] || { echo "Falta o IP do robo."; exit 1; }
            ROBOT_IP="$2"; shift 2 ;;
        --server-ip)
            [[ -n "${2:-}" ]] || { echo "Falta o IP do servidor."; exit 1; }
            SERVER_IP="$2"; shift 2 ;;
        --video-port)
            [[ -n "${2:-}" ]] || { echo "Falta a porta UDP."; exit 1; }
            REQUESTED_VIDEO_PORT="$2"; shift 2 ;;
        --api-port)
            [[ -n "${2:-}" ]] || { echo "Falta a porta da API."; exit 1; }
            API_PORT="$2"; shift 2 ;;
        *) echo "Argumento desconhecido: $1"; exit 1 ;;
    esac
done

[[ -z "$ROBOT_IP" ]] && { echo "Erro: falta --robot-ip"; exit 1; }

[[ -f "$ROS_SETUP" ]] || { echo "Erro: workspace ROS nao encontrado."; exit 1; }
command -v ffmpeg >/dev/null || { echo "Erro: FFmpeg nao esta instalado."; exit 1; }

if [[ ! -f "$ENV_FILE" ]]; then
    echo "Erro: falta $ENV_FILE"
    echo "Cria o ficheiro com LIMO_ADMIN_USER e LIMO_ADMIN_PASSWORD."
    exit 1
fi

set -a
source "$ENV_FILE"
set +a

: "${LIMO_ADMIN_USER:?Falta LIMO_ADMIN_USER em $ENV_FILE}"
: "${LIMO_ADMIN_PASSWORD:?Falta LIMO_ADMIN_PASSWORD em $ENV_FILE}"

if ! sudo -n -l "$RESET_DST" >/dev/null 2>&1; then
    echo "Erro: falta o setup do reset USB. Corre primeiro: ~/carro.sh --setup"
    exit 1
fi

if [[ -n "$REQUESTED_VIDEO_PORT" ]] &&
   { ! [[ "$REQUESTED_VIDEO_PORT" =~ ^[0-9]+$ ]] ||
     (( REQUESTED_VIDEO_PORT < 1 || REQUESTED_VIDEO_PORT > 65535 )); }; then
    echo "Erro: porta UDP invalida: $REQUESTED_VIDEO_PORT"
    exit 1
fi

stop_all
pkill -INT -f orbbec_camera_node 2>/dev/null
sleep 2

source "$ROS_SETUP"
export ROS_DOMAIN_ID=2
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export ROS_LOCALHOST_ONLY=0
export SERVER_IP

echo "A verificar Rosbridge..."
if ss -H -ltn 'sport = :9090' 2>/dev/null | grep -q .; then
    echo "Rosbridge ja ativo na porta 9090; vou reutilizar."
else
    echo "A iniciar Rosbridge..."
    setsid nohup ros2 launch rosbridge_server rosbridge_websocket_launch.xml \
        address:=0.0.0.0 port:=9090 > "$LOGS/rosbridge.log" 2>&1 &
    echo $! > "$LOGS/rosbridge.pid"
fi

echo "A aguardar Rosbridge..."
if ! python3 - "$ROBOT_IP" <<'PY_WAIT'
import socket
import sys
import time

host = sys.argv[1]
deadline = time.time() + 30

while time.time() < deadline:
    try:
        with socket.create_connection((host, 9090), timeout=2):
            print("Rosbridge disponivel.")
            sys.exit(0)
    except OSError:
        time.sleep(1)

print("Erro: Rosbridge nao ficou disponivel na porta 9090.")
sys.exit(1)
PY_WAIT
then
    echo "Verifica $LOGS/rosbridge.log"
    exit 1
fi

echo "A iniciar LIMO..."
setsid nohup ros2 launch limo_bringup limo_start.launch.py \
    > "$LOGS/limo.log" 2>&1 &
echo $! > "$LOGS/limo.pid"
echo "A aguardar os sensores ROS ficarem visiveis antes de ligar o backend..."
sleep 8

echo "A autenticar e registar o LIMO no backend..."

VIDEO_PORT=$(python3 - "$SERVER_IP" "$API_PORT" "$ROBOT_IP" "$LIMO_ADMIN_USER" "$LIMO_ADMIN_PASSWORD" <<'PY_REGISTER'
import ipaddress
import json
import sys
import urllib.error
import urllib.request

server, api_port, robot_ip, username, password = sys.argv[1:]
base = f"http://{server}:{api_port}"

def request(path, method="GET", token=None, data=None):
    headers = {}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        base + path,
        data=body,
        headers=headers,
        method=method
    )

    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            content = response.read().decode("utf-8")
            return json.loads(content) if content else {}
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {error.code}: {detail}") from error

def same_ip(first, second):
    try:
        return ipaddress.ip_address(first) == ipaddress.ip_address(second)
    except ValueError:
        return False

try:
    login = request(
        "/api/login",
        method="POST",
        data={
            "username": username,
            "password": password
        }
    )

    token = login["access_token"]

    robots = request("/api/robots", token=token)

    if isinstance(robots, dict):
        robots = robots.get("robots", [])

    robot = next(
        (
            item for item in robots
            if same_ip(str(item.get("host", "")), robot_ip)
        ),
        None
    )

    if robot is None:
        robot = request(
            "/api/robots",
            method="POST",
            token=token,
            data={
                "name": f"LIMO-{robot_ip}",
                "host": robot_ip,
                "port": 9090
            }
        )
        print(
            f"Robô registado: {robot.get('name', robot_ip)}",
            file=sys.stderr
        )
    else:
        print(
            f"Robô ja registado: {robot.get('name', robot_ip)}",
            file=sys.stderr
        )

    robot_id = robot["id"]
    video_port = int(robot["video_port"])

    if not 1 <= video_port <= 65535:
        raise ValueError(f"Porta UDP invalida atribuida pelo backend: {video_port}")

    request(
        f"/api/robots/{robot_id}/connect",
        method="POST",
        token=token
    )

    print(f"PORT:{video_port}", file=sys.stderr)
    print(video_port)

except Exception as error:
    print(f"Erro no registo/ligacao do LIMO: {error}", file=sys.stderr)
    sys.exit(1)
PY_REGISTER
) || {
    echo "Nao foi possivel registar ou ligar o LIMO."
    echo "Verifica se o backend esta acessivel em http://$SERVER_IP:$API_PORT"
    exit 1
}

if ! [[ "$VIDEO_PORT" =~ ^[0-9]+$ ]] ||
   (( VIDEO_PORT < 1 || VIDEO_PORT > 65535 )); then
    echo "Erro: porta UDP invalida recebida do backend: $VIDEO_PORT"
    exit 1
fi

if [[ -n "$REQUESTED_VIDEO_PORT" ]] &&
   [[ "$REQUESTED_VIDEO_PORT" != "$VIDEO_PORT" ]]; then
    echo "AVISO: a porta indicada manualmente ($REQUESTED_VIDEO_PORT)"
    echo "nao corresponde a porta atribuida pelo backend ($VIDEO_PORT)."
    echo "Vou utilizar a porta atribuida pelo backend."
fi

export VIDEO_PORT

echo "LIMO registado e ligacao solicitada."
echo "Porta UDP atribuida pelo backend: $VIDEO_PORT"

# Gestor da camara: video <-> point cloud
cat > "$MODE_PY" <<'PY_EOF'
#!/usr/bin/env python3
"""Keeps RGB and depth streams alive while the dashboard switches its view."""
import json
import os
import signal
import subprocess
import time
from array import array

import cv2
import numpy as np
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import CameraInfo, CompressedImage, Image, PointCloud2, PointField
from std_msgs.msg import String

# Keep both Orbbec streams active; the dashboard chooses which representation to show.
CAMERA_DRIVER = [
    "ros2", "launch", "orbbec_camera", "dabai.launch.py",
    "enable_color:=true", "enable_depth:=true",
    "enable_point_cloud:=false", "color_fps:=15", "depth_fps:=15",
    "enable_ir_long_exposure:=false",
]


def interrupt(signum, frame):  # noqa: ARG001
    raise KeyboardInterrupt


def stop_group(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGINT)
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)
    except ProcessLookupError:
        pass


class CameraModeNode(Node):
    def __init__(self):
        super().__init__("camera_mode")
        self.camera_proc = None
        self.frame_count = 0
        self.cloud_count = 0
        self.last_cloud_at = 0.0
        self.depth_camera_info = None
        self.cloud_grid = None
        self.mode = None
        self.busy = False
        self.target = None
        self.last_error = None
        self.status_pub = self.create_publisher(String, "/camera_mode_status", 10)
        self.video_pub = self.create_publisher(CompressedImage, "/camera/video/compressed", 2)
        self.cloud_pub = self.create_publisher(PointCloud2, "/camera/depth/points", 1)
        self.create_subscription(String, "/camera_mode", self.on_mode, 10)
        self.create_subscription(Image, "/camera/color/image_raw", self.on_color_frame, 2)
        self.create_subscription(Image, "/camera/depth/image_raw", self.on_depth_frame, 2)
        self.create_subscription(CameraInfo, "/camera/depth/camera_info", self.on_depth_info, 2)
        self.create_timer(1.0, self.publish_status)

        try:
            self.start_camera_driver()
        except Exception as exc:  # Keep RGB working if the depth side is unavailable.
            self.last_error = str(exc)
            self.get_logger().error(f"Driver de profundidade indisponivel: {exc}")
        self.mode = "video"
        self.publish_status()
        self.get_logger().info("RGB e profundidade ativos; a consola seleciona a imagem a apresentar.")

    def publish_status(self):
        if self.busy:
            status = {"state": "switching", "target": self.target, "mode": None, "seconds": 0}
        elif self.last_error:
            status = {"state": "error", "target": self.target, "mode": None, "error": self.last_error}
        else:
            status = {"state": "ready", "mode": self.mode}
        self.status_pub.publish(String(data=json.dumps(status)))

    def start_camera_driver(self):
        if self.camera_proc is not None and self.camera_proc.poll() is None:
            return
        self.camera_proc = subprocess.Popen(
            CAMERA_DRIVER,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(25):
            if self.camera_proc.poll() is not None:
                raise RuntimeError(f"Driver Orbbec terminou com código {self.camera_proc.returncode}")
            color_topic = subprocess.run(
                ["ros2", "topic", "type", "/camera/color/image_raw"],
                capture_output=True, text=True, timeout=5,
            )
            depth_topic = subprocess.run(
                ["ros2", "topic", "type", "/camera/depth/image_raw"],
                capture_output=True, text=True, timeout=5,
            )
            if color_topic.returncode == 0 and depth_topic.returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError("Os tópicos RGB e de profundidade da Orbbec não ficaram disponíveis")

    def on_color_frame(self, msg):
        if self.mode != "video" or msg.encoding != "rgb8" or msg.width != 640 or msg.height != 480:
            return
        row_size = msg.width * 3
        raw = bytes(msg.data)
        packed = raw if msg.step == row_size else b"".join(
            raw[y * msg.step:y * msg.step + row_size] for y in range(msg.height)
        )
        frame = np.frombuffer(packed, dtype=np.uint8).reshape(msg.height, msg.width, 3)
        ok, encoded = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
        if not ok:
            return
        compressed = CompressedImage()
        compressed.header = msg.header
        compressed.format = "jpeg"
        compressed.data = encoded.tobytes()
        self.video_pub.publish(compressed)
        self.frame_count += 1
        if self.frame_count % 100 == 1:
            self.get_logger().info(f"RGB comprimido publicado por ROS: {self.frame_count} frames")

    def on_depth_info(self, msg):
        fx, fy, cx, cy = msg.k[0], msg.k[4], msg.k[2], msg.k[5]
        if fx <= 0 or fy <= 0:
            return
        self.depth_camera_info = (fx, fy, cx, cy)

    def on_depth_frame(self, msg):
        if self.mode != "pointcloud" or self.depth_camera_info is None:
            return
        now = time.monotonic()
        if now - self.last_cloud_at < 0.1:
            return
        if msg.encoding not in ("16UC1", "MONO16") or msg.width <= 0 or msg.height <= 0:
            return

        fx, fy, cx, cy = self.depth_camera_info
        stride = max(1, int(np.ceil(np.sqrt((msg.width * msg.height) / 16000))))
        if self.cloud_grid is None or self.cloud_grid[2] != (msg.width, msg.height, stride):
            us = np.arange(stride // 2, msg.width, stride, dtype=np.float32)
            vs = np.arange(stride // 2, msg.height, stride, dtype=np.float32)
            uu, vv = np.meshgrid(us, vs)
            self.cloud_grid = (uu, vv, (msg.width, msg.height, stride))

        depth_dtype = np.dtype(">u2" if msg.is_bigendian else "<u2")
        depth = np.ndarray(
            (msg.height, msg.width), dtype=depth_dtype, buffer=msg.data,
            strides=(msg.step, 2),
        )
        sampled = depth[stride // 2::stride, stride // 2::stride].astype(np.float32) * 0.001
        valid = np.isfinite(sampled) & (sampled >= 0.05) & (sampled <= 12.0)
        rows, cols = np.nonzero(valid)
        if not rows.size:
            return

        uu, vv, _ = self.cloud_grid
        z = sampled[rows, cols]
        xyz = np.empty((z.size, 3), dtype="<f4")
        xyz[:, 0] = (uu[rows, cols] - cx) * z / fx
        xyz[:, 1] = (vv[rows, cols] - cy) * z / fy
        xyz[:, 2] = z

        cloud = PointCloud2()
        cloud.header = msg.header
        cloud.height = 1
        cloud.width = int(z.size)
        cloud.fields = [
            PointField(name="x", offset=0, datatype=PointField.FLOAT32, count=1),
            PointField(name="y", offset=4, datatype=PointField.FLOAT32, count=1),
            PointField(name="z", offset=8, datatype=PointField.FLOAT32, count=1),
        ]
        cloud.is_bigendian = False
        cloud.point_step = 12
        cloud.row_step = cloud.width * cloud.point_step
        cloud.is_dense = True
        cloud.data = array("B", xyz.tobytes())
        self.cloud_pub.publish(cloud)
        self.last_cloud_at = now
        self.cloud_count += 1
        if self.cloud_count % 50 == 1:
            self.get_logger().info(f"Point cloud compacta publicada: {cloud.width} pontos")

    def on_mode(self, msg):
        requested = msg.data.strip()
        if requested not in ("video", "pointcloud") or self.busy or requested == self.mode:
            return

        self.busy = True
        self.target = requested
        self.last_error = None
        self.publish_status()
        try:
            self.get_logger().info(f"Alternância da vista para {requested}; RGB e profundidade continuam ativos")
            self.start_camera_driver()
            self.mode = requested
            self.last_error = None
        except Exception as exc:
            self.last_error = str(exc)
            self.get_logger().error(f"Falha a alternar fluxo: {exc}")
        finally:
            self.busy = False
            self.target = None
            self.publish_status()

    def stop(self):
        # Stop software streams cleanly; do not power-cycle the camera over USB.
        stop_group(self.camera_proc)
        self.camera_proc = None


def main():
    signal.signal(signal.SIGINT, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    rclpy.init()
    node = CameraModeNode()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.stop()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
PY_EOF

chmod +x "$MODE_PY"

echo "A iniciar gestor da camara..."
setsid nohup python3 "$MODE_PY" > "$LOGS/camera_mode.log" 2>&1 &
echo $! > "$LOGS/camera_mode.pid"

sleep 8

if kill -0 "$(cat "$LOGS/camera_mode.pid")" 2>/dev/null \
   && pgrep -f "rtp://$SERVER_IP:$VIDEO_PORT" >/dev/null; then
    CAM_STATE="video a enviar"
else
    CAM_STATE="ATENCAO: verificar $LOGS/camera_mode.log"
fi

echo ""
echo "================================"
echo " LIMO iniciado!"
echo "================================"
echo "Robo: $ROBOT_IP"
echo "Servidor: $SERVER_IP"
echo "Rosbridge: porta 9090"
echo "Porta UDP: $VIDEO_PORT"
echo "Camara: $SERVER_IP:$VIDEO_PORT ($CAM_STATE)"
echo "Botao do site: video <-> point cloud"
echo ""
echo "Logs: $LOGS/ | Parar tudo: ~/carro.sh --stop"
