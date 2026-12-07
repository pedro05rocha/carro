"""
LIMO Fleet API.

Telemetry and cmd_vel are proxied through this authenticated server.
The front camera is received through RTP and streamed to the dashboard
using MJPEG over HTTP.
"""

import asyncio
import ipaddress
import json
import os
import time
import uuid
import base64
import math
import struct
import sys
from array import array

from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import jwt
import websockets

from fastapi import (
    FastAPI,
    HTTPException,
    WebSocket,
    WebSocketDisconnect,
    Depends,
    Response
)

from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.responses import StreamingResponse

from pydantic import BaseModel, Field, IPvAnyAddress
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from .metrics import REGISTRY, refresh_metrics, remove_robot_metrics, CMD_VEL_COMMANDS, CONTROL_KEY_PRESSES, EMERGENCY_STOPS


# ============================================================
# CONFIGURATION
# ============================================================

SECRET = os.getenv("LIMO_SECRET_KEY", "")

USER = os.getenv("LIMO_ADMIN_USER", "admin")
PASSWORD = os.getenv("LIMO_ADMIN_PASSWORD", "")

DB = Path(os.getenv("LIMO_DB", "./robots.json"))

security = HTTPBearer(auto_error=False)

# RTP camera configuration

CAMERA_HOST = os.getenv("LIMO_CAMERA_HOST", "0.0.0.0")
CAMERA_PORT_START = int(os.getenv("LIMO_CAMERA_PORT_START", os.getenv("LIMO_CAMERA_PORT", "5006")))
CAMERA_PORT_END = int(os.getenv("LIMO_CAMERA_PORT_END", "5022"))
CAMERA_PORT_STEP = int(os.getenv("LIMO_CAMERA_PORT_STEP", "2"))
CAMERA_LOCAL_PORT_START = int(os.getenv("LIMO_CAMERA_LOCAL_PORT_START", "15000"))

FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")


# ROS 2 topics subscribed through rosbridge

TOPICS = {
    "/scan": "sensor_msgs/msg/LaserScan",
    "/imu": "sensor_msgs/msg/Imu",
    "/odom": "nav_msgs/msg/Odometry",
    "/limo_status": "limo_msgs/msg/LimoStatus"
}

# Point cloud (só é subscrito quando o site pede o modo pointcloud)
POINTCLOUD_TOPIC = os.getenv("LIMO_POINTCLOUD_TOPIC", "/camera/depth/points")
POINTCLOUD_TYPE = "sensor_msgs/msg/PointCloud2"
ROS_CAMERA_VIDEO_TOPIC = os.getenv("LIMO_ROS_CAMERA_VIDEO_TOPIC", "/camera/video/compressed")
ROS_CAMERA_VIDEO_TYPE = "sensor_msgs/msg/CompressedImage"
POINTCLOUD_MAX_POINTS = int(os.getenv("LIMO_POINTCLOUD_MAX_POINTS", "16000"))
POINTCLOUD_THROTTLE_MS = int(os.getenv("LIMO_POINTCLOUD_THROTTLE_MS", "100"))

pointcloud_listeners = {}  # robot_id -> conjunto de filas (uma por cliente)

# Estado da troca de modo da câmara, publicado pelo robô (camera_mode_node.py)
CAMERA_STATUS_TOPIC = "/camera_mode_status"
CAMERA_STATUS_TYPE = "std_msgs/msg/String"
CAMERA_SWITCH_TIMEOUT_S = int(os.getenv("LIMO_CAMERA_SWITCH_TIMEOUT", "60"))


# ============================================================
# GLOBAL STATE
# ============================================================

robots = {}

listeners = set()

lease = {
    "user": None,
    "robot": None,
    "until": 0
}

lock = asyncio.Lock()


# Each robot receives RTP on its own published UDP port. The destination port,
# not the source IP, identifies the robot (Docker Desktop may NAT source IPs).
camera_frames = {}
camera_sequences = {}
camera_frame_at = {}
camera_last_packet_at = {}
camera_sender_ips = {}
camera_conditions = {}
camera_processes = {}
camera_worker_tasks = {}
camera_local_ports = {}
camera_ingress_tasks = {}
camera_ingress_transports = {}
camera_next_local_port = CAMERA_LOCAL_PORT_START


# ============================================================
# DATA MODELS
# ============================================================

class Login(BaseModel):
    username: str
    password: str


class RobotIn(BaseModel):
    name: str = Field(min_length=1, max_length=48)
    host: IPvAnyAddress
    port: int = Field(default=9090, ge=1, le=65535)


class Move(BaseModel):
    linear: float = Field(ge=-0.6, le=0.6)
    angular: float = Field(ge=-1.5, le=1.5)
    key: str | None = Field(default=None, pattern=r'^(w|a|s|d|q|e|z|c|button|control)$')


class StopRequest(BaseModel):
    robot_id: str | None = None


class CameraMode(BaseModel):
    mode: str = Field(pattern=r'^(video|pointcloud)$')


# ============================================================
# DATABASE
# ============================================================

def persist():
    """
    Saves registered robots to the JSON database.
    """

    DB.parent.mkdir(parents=True, exist_ok=True)

    data = [
        {
            key: robot[key]
            for key in ("id", "name", "host", "port", "status", "video_port")
        }
        for robot in robots.values()
    ]

    DB.write_text(
        json.dumps(data, indent=2),
        encoding="utf-8"
    )


# ============================================================
# AUTHENTICATION
# ============================================================

def claims(token):
    """
    Validates a JWT token and returns its claims.
    """

    try:
        return jwt.decode(
            token,
            SECRET,
            algorithms=["HS256"]
        )

    except Exception:
        raise HTTPException(
            status_code=401,
            detail="Sessão inválida ou expirada"
        )


async def user_dep(
    credentials: HTTPAuthorizationCredentials | None = Depends(security)
):
    """
    Authenticates HTTP requests.
    """

    if not credentials:
        raise HTTPException(
            status_code=401,
            detail="Autenticação necessária"
        )

    return claims(credentials.credentials)["sub"]


def make_token(user):
    """
    Creates an authentication token valid for 8 hours.
    """

    return jwt.encode(
        {
            "sub": user,
            "exp": datetime.now(timezone.utc) + timedelta(hours=8)
        },
        SECRET,
        algorithm="HS256"
    )


# ============================================================
# CAMERA RECEIVER
# ============================================================

def normalize_ip(value):
    try:
        return ipaddress.ip_address(str(value).split("%", 1)[0]).compressed
    except ValueError:
        return None


def allocate_camera_port():
    """Return the first unused per-robot RTP port in the configured range."""
    used = {
        int(robot["video_port"])
        for robot in robots.values()
        if robot.get("video_port") is not None
    }
    for port in range(CAMERA_PORT_START, CAMERA_PORT_END + 1, CAMERA_PORT_STEP):
        if port not in used:
            return port
    raise HTTPException(
        status_code=409,
        detail="Não há portas de vídeo disponíveis. Aumenta LIMO_CAMERA_PORT_END."
    )


async def publish_camera_frame(robot_id, frame):
    """Store the latest frame for one robot and wake its MJPEG viewers."""
    condition = camera_conditions.setdefault(robot_id, asyncio.Condition())
    async with condition:
        camera_frames[robot_id] = frame
        camera_sequences[robot_id] = camera_sequences.get(robot_id, 0) + 1
        camera_frame_at[robot_id] = time.time()
        condition.notify_all()


async def camera_decoder(robot_id, local_port):
    """Decode the RTP packets already separated by the UDP ingress router."""
    while robot_id in robots:
        process = None
        try:
            command = [
                FFMPEG, "-hide_banner", "-loglevel", "error",
                "-fflags", "nobuffer", "-flags", "low_delay",
                "-protocol_whitelist", "file,udp,rtp",
                "-i", f"rtp://127.0.0.1:{local_port}?sources=127.0.0.1",
                "-an", "-c:v", "mjpeg", "-q:v", "5",
                "-f", "image2pipe", "pipe:1"
            ]
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL
            )
            camera_processes[robot_id] = process
            buffer = bytearray()

            while True:
                chunk = await process.stdout.read(65536)
                if not chunk:
                    break
                buffer.extend(chunk)
                while True:
                    start = buffer.find(b"\xff\xd8")
                    if start == -1:
                        buffer.clear()
                        break
                    if start > 0:
                        del buffer[:start]
                    end = buffer.find(b"\xff\xd9", 2)
                    if end == -1:
                        break
                    await publish_camera_frame(robot_id, bytes(buffer[:end + 2]))
                    del buffer[:end + 2]
                if len(buffer) > 10 * 1024 * 1024:
                    buffer.clear()

            if process.returncode is None:
                await process.wait()
        except asyncio.CancelledError:
            raise
        except FileNotFoundError:
            print("Camera error: FFmpeg was not found in the backend container.")
            await asyncio.sleep(5)
        except Exception as error:
            print(f"Camera decoder error for {robot_id}: {error}")
            await asyncio.sleep(3)
        finally:
            if process and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            if camera_processes.get(robot_id) is process:
                camera_processes.pop(robot_id, None)
        if robot_id in robots:
            await asyncio.sleep(1)


class CameraIngress(asyncio.DatagramProtocol):
    """Receive one robot's RTP stream on its dedicated UDP destination port."""
    def __init__(self, robot_id):
        self.robot_id = robot_id
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport
        camera_ingress_transports[self.robot_id] = transport
        print(
            f"Camera RTP listening for {robots[self.robot_id]['name']} "
            f"on UDP {robots[self.robot_id]['video_port']}."
        )

    def datagram_received(self, packet, address):
        global camera_next_local_port
        robot_id = self.robot_id
        if robot_id not in robots:
            return

        source_ip = normalize_ip(address[0])
        camera_last_packet_at[robot_id] = time.time()
        camera_sender_ips[robot_id] = source_ip

        port = camera_local_ports.get(robot_id)
        if port is None:
            port = camera_next_local_port
            if port >= CAMERA_LOCAL_PORT_START + 10000:
                print("Camera RTP router has reached its local decoder-port limit.")
                return
            camera_next_local_port += 2
            camera_local_ports[robot_id] = port
            camera_worker_tasks[robot_id] = asyncio.create_task(
                camera_decoder(robot_id, port)
            )

        self.transport.sendto(packet, ("127.0.0.1", port))


async def camera_receiver(robot_id):
    """Listen on the UDP port assigned to one robot and forward RTP to FFmpeg."""
    loop = asyncio.get_running_loop()
    while robot_id in robots:
        transport = None
        try:
            robot = robots[robot_id]
            video_port = int(robot["video_port"])
            transport, _ = await loop.create_datagram_endpoint(
                lambda: CameraIngress(robot_id),
                local_addr=(CAMERA_HOST, video_port)
            )
            await asyncio.Future()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            print(f"Camera RTP receiver error for {robot_id}: {error}")
            await asyncio.sleep(3)
        finally:
            if transport:
                transport.close()
            camera_ingress_transports.pop(robot_id, None)
            decoder_task = camera_worker_tasks.pop(robot_id, None)
            if decoder_task:
                decoder_task.cancel()
                await asyncio.gather(decoder_task, return_exceptions=True)
            camera_processes.pop(robot_id, None)
            camera_local_ports.pop(robot_id, None)


# CAMERA STREAM ENDPOINT
# ============================================================

async def camera_stream_generator(robot_id):
    """
    Sends JPEG frames as an MJPEG multipart stream.
    """

    sequence = -1
    condition = camera_conditions.setdefault(robot_id, asyncio.Condition())

    while True:

        async with condition:

            try:

                await asyncio.wait_for(
                    condition.wait_for(
                        lambda: camera_sequences.get(robot_id, 0) != sequence
                    ),
                    timeout=15
                )

            except asyncio.TimeoutError:
                continue

            frame = camera_frames.get(robot_id)
            sequence = camera_sequences.get(robot_id, 0)

        if not frame:
            continue

        yield (
            b"--frame\r\n"
            b"Content-Type: image/jpeg\r\n"
            b"Content-Length: "
            + str(len(frame)).encode()
            + b"\r\n\r\n"
            + frame
            + b"\r\n"
        )


async def remove_robot_camera(robot_id):
    pointcloud_listeners.pop(robot_id, None)
    ingress_task = camera_ingress_tasks.pop(robot_id, None)
    if ingress_task:
        ingress_task.cancel()
        await asyncio.gather(ingress_task, return_exceptions=True)
    transport = camera_ingress_transports.pop(robot_id, None)
    if transport:
        transport.close()
    task = camera_worker_tasks.pop(robot_id, None)
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    camera_processes.pop(robot_id, None)
    camera_local_ports.pop(robot_id, None)
    camera_frames.pop(robot_id, None)
    camera_frame_at.pop(robot_id, None)
    camera_last_packet_at.pop(robot_id, None)
    camera_sender_ips.pop(robot_id, None)
    camera_sequences.pop(robot_id, None)
    camera_conditions.pop(robot_id, None)

# ============================================================
# POINT CLOUD
# ============================================================

def decode_pointcloud(msg):
    """
    Converte um PointCloud2 (JSON do rosbridge) em floats little-endian
    x,y,z intercalados, reduzidos a POINTCLOUD_MAX_POINTS.
    """

    fields = {f["name"]: f for f in msg.get("fields", [])}

    # datatype 7 = FLOAT32
    if not all(name in fields and fields[name].get("datatype") == 7 for name in "xyz"):
        return None

    data = msg.get("data")

    if isinstance(data, str):
        data = base64.b64decode(data)
    else:
        data = bytes(data or [])

    step = msg.get("point_step") or 0

    if not step or not data:
        return None

    total = len(data) // step
    offsets = (fields["x"]["offset"], fields["y"]["offset"], fields["z"]["offset"])
    if (
        msg.get("is_dense")
        and step == 12
        and offsets == (0, 4, 8)
        and not msg.get("is_bigendian")
        and sys.byteorder == "little"
        and total <= POINTCLOUD_MAX_POINTS
    ):
        # The robot's projector already filters invalid pixels and sends a
        # packed little-endian XYZ buffer, so it can go straight to the viewer.
        return data[:total * step]

    # ceil evita exceder o limite (a divisão inteira anterior podia deixar
    # passar quase o dobro dos pontos quando total ficava perto de 2x o limite).
    stride = max(1, math.ceil(total / POINTCLOUD_MAX_POINTS))
    endian = ">" if msg.get("is_bigendian") else "<"
    ox, oy, oz = fields["x"]["offset"], fields["y"]["offset"], fields["z"]["offset"]

    points = array("f")

    for i in range(0, total, stride):
        base = i * step
        x = struct.unpack_from(endian + "f", data, base + ox)[0]
        y = struct.unpack_from(endian + "f", data, base + oy)[0]
        z = struct.unpack_from(endian + "f", data, base + oz)[0]

        if math.isfinite(x) and math.isfinite(y) and math.isfinite(z) and z > 0:
            points.extend((x, y, z))

    if not points:
        return None

    # Se vier em milímetros, converte para metros
    if max(points[2::3]) > 100:
        points = array("f", (value * 0.001 for value in points))

    if sys.byteorder == "big":
        points.byteswap()

    return points.tobytes()


def push_pointcloud(robot_id, payload):
    """Entrega a nuvem mais recente a cada cliente, descartando a antiga."""

    for queue in tuple(pointcloud_listeners.get(robot_id, ())):

        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass

        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass


async def set_pointcloud_subscription(robot, enabled):
    """Receive the robot's compact, pre-projected XYZ stream only in 3D mode."""

    ws = robot.get("ws")

    if not ws or robot["status"] != "connected":
        return

    if enabled:
        message = {
            "op": "subscribe",
            "topic": POINTCLOUD_TOPIC,
            "type": POINTCLOUD_TYPE,
            "throttle_rate": POINTCLOUD_THROTTLE_MS,
            "queue_length": 1,
        }
    else:
        message = {"op": "unsubscribe", "topic": POINTCLOUD_TOPIC}
    await ws.send(json.dumps(message))


async def set_ros_camera_video_subscription(robot, enabled):
    """Recebe o vídeo RGB comprimido pelo rosbridge, sem depender de UDP/RTP."""
    ws = robot.get("ws")
    if not ws or robot["status"] != "connected":
        return

    message = ({
        "op": "subscribe",
        "topic": ROS_CAMERA_VIDEO_TOPIC,
        "type": ROS_CAMERA_VIDEO_TYPE,
        "throttle_rate": 100,
        "queue_length": 1,
    } if enabled else {"op": "unsubscribe", "topic": ROS_CAMERA_VIDEO_TOPIC})
    await ws.send(json.dumps(message))

# ============================================================
# CAMERA MODE STATUS (robô -> backend)
# ============================================================

def new_camera_status():
    return {"state": "unknown", "mode": None, "target": None, "error": None}


def camera_status_of(robot):
    return robot.setdefault("camera_status", new_camera_status())


def expire_camera_switch(robot):
    """Se o robô nunca confirmou a troca, deixa de mostrar 'a trocar'."""

    status = camera_status_of(robot)
    started = status.get("started_at")

    if (
        status["state"] == "switching"
        and started
        and time.time() - started > CAMERA_SWITCH_TIMEOUT_S
    ):
        status.update(
            state="error",
            target=None,
            error="O robô não confirmou a troca (o camera_mode_node está a correr?)"
        )


def camera_status_public(robot):
    expire_camera_switch(robot)

    return {
        key: value
        for key, value in camera_status_of(robot).items()
        if key not in ("started_at", "acked")
    }


def broadcast_camera_status(rid, robot):
    event = {
        "type": "camera_mode",
        "robot_id": rid,
        "status": camera_status_public(robot)
    }

    for queue in tuple(listeners):
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass


async def handle_camera_status(rid, msg):
    """
    Processa o estado que o robô publica em /camera_mode_status.

    Durante uma troca pedida por este backend, só aceita o resultado depois
    de o robô confirmar que a recebeu (estado 'switching' com o mesmo alvo);
    assim um 'ready' ou 'error' antigo, repetido a cada segundo, não conta.
    """

    robot = robots.get(rid)

    if robot is None:
        return

    try:
        incoming = json.loads(msg.get("data") or "{}")
    except (TypeError, ValueError):
        return

    state = incoming.get("state")
    mode = incoming.get("mode")
    target = incoming.get("target")

    status = camera_status_of(robot)
    before = camera_status_public(robot)

    if status["state"] == "switching" and status.get("target") is not None:

        want = status["target"]

        if state == "switching" and target == want:
            status["acked"] = True

        elif not status.get("acked"):
            return

        elif state == "ready" and mode == want:
            status.update(state="ready", mode=want, target=None, error=None)

        elif state == "error" and target == want:
            status.update(
                state="error",
                target=None,
                error=incoming.get("error") or "Falha ao trocar de modo"
            )

        else:
            return

    elif state == "ready" and mode in ("video", "pointcloud"):
        status.update(state="ready", mode=mode, target=None, error=None)

    elif state == "switching":
        # troca iniciada fora deste backend (por exemplo, no arranque do robô)
        status.update(
            state="switching",
            target=target,
            error=None,
            acked=True,
            started_at=time.time()
        )

    elif state == "error":
        status.update(
            state="error",
            target=None,
            error=incoming.get("error") or "Falha ao trocar de modo"
        )

    else:
        return

    # Só liga/desliga a subscrição quando o modo realmente muda
    if status["state"] == "ready" and robot.get("camera_mode") != status["mode"]:
        robot["camera_mode"] = status["mode"]
        await set_pointcloud_subscription(robot, status["mode"] == "pointcloud")
        await set_ros_camera_video_subscription(robot, status["mode"] == "video")

    if camera_status_public(robot) != before:
        broadcast_camera_status(rid, robot)


# ============================================================
# ROBOT COMMUNICATION
# ============================================================

async def publish(robot, topic, typ, msg):
    """
    Publishes a ROS 2 message through rosbridge.
    """

    ws = robot.get("ws")

    if not ws or robot["status"] != "connected":

        raise HTTPException(
            status_code=409,
            detail="Robô desligado; comando bloqueado"
        )

    await ws.send(
        json.dumps({
            "op": "publish",
            "topic": topic,
            "msg": msg,
            "type": typ
        })
    )


async def stop(robot):
    """
    Sends a zero velocity command to the robot.
    """

    if robot.get("ws") and robot["status"] == "connected":

        try:

            await publish(
                robot,
                "/cmd_vel",
                "geometry_msgs/msg/Twist",
                {
                    "linear": {
                        "x": 0,
                        "y": 0,
                        "z": 0
                    },
                    "angular": {
                        "x": 0,
                        "y": 0,
                        "z": 0
                    }
                }
            )

        except Exception:
            pass


async def ros_reader(rid):
    """
    Connects to rosbridge and receives robot telemetry.
    """

    robot = robots[rid]

    url = f"ws://{robot['host']}:{robot['port']}"

    latency_task = None

    try:

        async with websockets.connect(
            url,
            open_timeout=5,
            ping_interval=10,
            ping_timeout=5,
            max_size=16 * 1024 * 1024
        ) as ws:

            robot["ws"] = ws
            robot["status"] = "connected"
            robot["connected_at"] = time.time()
            robot["latency_ms"] = None

            # Measure WebSocket latency

            async def measure_latency():

                while True:

                    try:

                        start = time.perf_counter()

                        pong = await ws.ping()

                        await asyncio.wait_for(
                            pong,
                            timeout=3
                        )

                        robot["latency_ms"] = round(
                            (time.perf_counter() - start) * 1000,
                            1
                        )

                    except Exception:

                        robot["latency_ms"] = None
                        break

                    await asyncio.sleep(1)

            latency_task = asyncio.create_task(
                measure_latency()
            )

            # Subscribe to all configured ROS topics

            for topic, typ in TOPICS.items():

                await ws.send(
                    json.dumps({
                        "op": "subscribe",
                        "topic": topic,
                        "type": typ,
                        "throttle_rate": 100,
                        "queue_length": 1
                    })
                )

            # Estado da troca de modo da câmara (publicado pelo robô)
            await ws.send(
                json.dumps({
                    "op": "subscribe",
                    "topic": CAMERA_STATUS_TOPIC,
                    "type": CAMERA_STATUS_TYPE,
                    "queue_length": 1
                })
            )

            # Se o backend reiniciou com o robô em modo point cloud
            if robot.get("camera_mode") == "pointcloud":
                await set_pointcloud_subscription(robot, True)
            elif robot.get("camera_mode") == "video":
                await set_ros_camera_video_subscription(robot, True)
                
            # Receive messages from rosbridge

            async for raw in ws:

                message = json.loads(raw)

                if (
                    message.get("op") == "publish"
                    and message.get("topic") == CAMERA_STATUS_TOPIC
                ):

                    await handle_camera_status(rid, message.get("msg") or {})

                    continue

                if (
                    message.get("op") == "publish"
                    and message.get("topic") == ROS_CAMERA_VIDEO_TOPIC
                ):
                    try:
                        payload = (message.get("msg") or {}).get("data")
                        if isinstance(payload, str):
                            payload = base64.b64decode(payload)
                        elif isinstance(payload, list):
                            payload = bytes(payload)
                        else:
                            payload = bytes(payload or [])
                        if payload:
                            await publish_camera_frame(rid, payload)
                            camera_last_packet_at[rid] = time.time()
                            camera_sender_ips[rid] = normalize_ip(robot.get("host"))
                    except Exception as error:
                        print(f"ROS camera decode error: {error}")
                    continue

                if (
                    message.get("op") == "publish"
                    and message.get("topic") == POINTCLOUD_TOPIC
                ):

                    try:
                        payload = await asyncio.to_thread(
                            decode_pointcloud,
                            message.get("msg") or {}
                        )
                    except Exception as error:
                        print(f"Point cloud decode error: {error}")
                        payload = None

                    if payload:
                        push_pointcloud(rid, payload)

                    continue

                if (
                    message.get("op") == "publish"
                    and message.get("topic") in TOPICS
                ):

                    topic = message["topic"]

                    robot["data"][topic] = message.get("msg")
                    robot.setdefault("last_seen", {})[topic] = time.time()

                    robot["updated_at"] = (
                        datetime.now(timezone.utc).isoformat()
                    )

                    # Convert ROS topic names into frontend keys

                    telemetry_data = {
                        topic_name.lstrip("/").replace("/", "_"): value
                        for topic_name, value in robot["data"].items()
                    }

                    telemetry_data["updated_at"] = robot["updated_at"]

                    event = {
                        "type": "telemetry",
                        "robot_id": rid,
                        "data": telemetry_data
                    }

                    # Send telemetry to connected dashboard clients

                    for queue in tuple(listeners):

                        try:
                            queue.put_nowait(event)

                        except asyncio.QueueFull:
                            pass

    except asyncio.CancelledError:

        raise

    except Exception as error:

        robot["status"] = "error"
        robot["last_error"] = str(error)

    finally:

        if latency_task:

            latency_task.cancel()

            await asyncio.gather(
                latency_task,
                return_exceptions=True
            )

        await stop(robot)

        robot["ws"] = None
        robot["latency_ms"] = None

        if robot["status"] != "error":
            robot["status"] = "offline"

        async with lock:

            if lease["robot"] == rid:

                lease.update({
                    "user": None,
                    "robot": None,
                    "until": 0
                })

        persist()


# ============================================================
# WATCHDOG
# ============================================================

async def watchdog():
    """
    Releases control if the command lease expires.
    """

    while True:

        await asyncio.sleep(0.2)

        if (
            lease["robot"]
            and time.monotonic() > lease["until"]
        ):

            robot = robots.get(lease["robot"])

            lease.update({
                "user": None,
                "robot": None,
                "until": 0
            })

            if robot:
                await stop(robot)


# ============================================================
# APPLICATION LIFECYCLE
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):

    # Load saved robots

    if DB.exists():

        try:

            saved_robots = json.loads(
                DB.read_text(encoding="utf-8")
            )

            for item in saved_robots:

                item.setdefault("video_port", None)
                robots[item["id"]] = {
                    **item,
                    "status": "offline",
                    "data": {},
                    "last_seen": {},
                    "task": None,
                    "ws": None,
                    "latency_ms": None
                }

        except Exception as error:

            print(f"Database loading error: {error}")

    # Keep valid, unique ports; migrate legacy 5004/null/duplicate assignments.
    assigned_ports = set()
    for robot in robots.values():
        try:
            port = int(robot.get("video_port"))
        except (TypeError, ValueError):
            port = None
        valid = (
            port is not None
            and port >= CAMERA_PORT_START
            and port <= CAMERA_PORT_END
            and (port - CAMERA_PORT_START) % CAMERA_PORT_STEP == 0
            and port not in assigned_ports
        )
        if valid:
            assigned_ports.add(port)
        else:
            robot["video_port"] = None
    for robot in robots.values():
        if robot.get("video_port") is None:
            robot["video_port"] = allocate_camera_port()
    persist()

    # Start watchdog

    watchdog_task = asyncio.create_task(watchdog())

    # Start one UDP receiver per registered robot.
    for rid in robots:
        camera_ingress_tasks[rid] = asyncio.create_task(camera_receiver(rid))

    try:

        yield

    finally:

        watchdog_task.cancel()
        for task in tuple(camera_ingress_tasks.values()):
            task.cancel()

        await asyncio.gather(
            watchdog_task,
            *camera_ingress_tasks.values(),
            return_exceptions=True
        )
        camera_ingress_tasks.clear()

        for robot in robots.values():

            await stop(robot)

            if robot.get("task"):
                robot["task"].cancel()

        await asyncio.gather(
            *[
                robot["task"]
                for robot in robots.values()
                if robot.get("task")
            ],
            return_exceptions=True
        )


# ============================================================
# FASTAPI APPLICATION
# ============================================================

app = FastAPI(
    title="LIMO Fleet API",
    version="1.0.0",
    lifespan=lifespan
)


# ============================================================
# CORS
# ============================================================

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv(
        "CORS_ORIGINS",
        "http://localhost:3000"
    ).split(","),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"]
)


# ============================================================
# HEALTH CHECK
# ============================================================

@app.get("/api/health")
async def health():

    return {
        "status": "ok"
    }


@app.get("/api/camera/port")
async def camera_port_for_robot(robot_ip: str):
    """Return the assigned RTP port for a registered robot IP."""
    requested_ip = normalize_ip(robot_ip)
    if not requested_ip:
        raise HTTPException(status_code=400, detail="IP do robô inválido")

    for robot in robots.values():
        if normalize_ip(robot.get("host")) == requested_ip:
            return {"robot_ip": requested_ip, "video_port": robot["video_port"]}

    raise HTTPException(status_code=404, detail="Este IP não está registado na frota")


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics():

    refresh_metrics(robots)

    return Response(
        generate_latest(REGISTRY),
        media_type=CONTENT_TYPE_LATEST
    )


# ============================================================
# CAMERA STATUS
# ============================================================

@app.get("/api/camera/status")
async def camera_status(
    robot_id: str | None = None,
    user: str = Depends(user_dep)
):
    if robot_id:
        get_robot(robot_id)
        now = time.time()
        return {
            "available": now - camera_frame_at.get(robot_id, 0) <= 5,
            "receiving": now - camera_last_packet_at.get(robot_id, 0) <= 5,
            "expected_source_ip": normalize_ip(get_robot(robot_id).get("host")),
            "last_source_ip": camera_sender_ips.get(robot_id),
            "video_port": get_robot(robot_id).get("video_port"),
            "local_decoder_port": camera_local_ports.get(robot_id)
        }
    now = time.time()
    return {
        "available": any(now - seen <= 5 for seen in camera_frame_at.values()),
        "receiving": any(now - seen <= 5 for seen in camera_last_packet_at.values())
    }


# ============================================================
# CAMERA STREAM
# ============================================================

@app.get("/api/camera/stream")
async def camera_stream(
    token: str,
    robot_id: str | None = None
):

    # Authenticate the video stream

    claims(token)

    if not robot_id:
        if len(robots) != 1:
            raise HTTPException(
                status_code=400,
                detail="Indica o robot_id para escolher a câmara correta"
            )
        robot_id = next(iter(robots))

    get_robot(robot_id)

    return StreamingResponse(
        camera_stream_generator(robot_id),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "X-Accel-Buffering": "no"
        }
    )


# ============================================================
# LOGIN
# ============================================================

@app.post("/api/login")
async def login(data: Login):

    if not SECRET:

        raise HTTPException(
            status_code=503,
            detail="Define LIMO_SECRET_KEY antes de iniciar o servidor"
        )

    if not PASSWORD:

        raise HTTPException(
            status_code=503,
            detail="Define LIMO_ADMIN_PASSWORD antes de iniciar o servidor"
        )

    if (
        data.username != USER
        or data.password != PASSWORD
    ):

        raise HTTPException(
            status_code=401,
            detail="Credenciais inválidas"
        )

    return {
        "access_token": make_token(data.username),
        "token_type": "bearer"
    }


# ============================================================
# ROBOT HELPERS
# ============================================================

def public(robot):
    """
    Returns only public robot information.
    """

    return {
        key: robot[key]
        for key in (
            "id",
            "name",
            "host",
            "port",
            "status",
            "video_port"
        )
    } | {
        "last_error": robot.get("last_error"),
        "latency_ms": robot.get("latency_ms")
    }


def get_robot(rid):

    if rid not in robots:

        raise HTTPException(
            status_code=404,
            detail="Robô não encontrado"
        )

    return robots[rid]


# ============================================================
# LIST ROBOTS
# ============================================================

@app.get("/api/robots")
async def list_robots(
    user: str = Depends(user_dep)
):

    return [
        public(robot)
        for robot in robots.values()
    ]


# ============================================================
# ADD ROBOT
# ============================================================

@app.post("/api/robots")
async def add_robot(
    data: RobotIn,
    user: str = Depends(user_dep)
):

    host = str(data.host)
    if any(normalize_ip(robot.get("host")) == normalize_ip(host) for robot in robots.values()):
        raise HTTPException(
            status_code=409,
            detail="Já existe um robô registado com esse IP. Cada robô precisa do seu próprio IP para separar a câmara."
        )

    rid = str(uuid.uuid4())
    video_port = allocate_camera_port()

    robots[rid] = {
        "id": rid,
        "name": data.name,
        "host": host,
        "port": data.port,
        "video_port": video_port,
        "status": "offline",
        "data": {},
        "task": None,
        "ws": None,
        "latency_ms": None
    }

    persist()
    camera_ingress_tasks[rid] = asyncio.create_task(camera_receiver(rid))

    return public(robots[rid])


# ============================================================
# DELETE ROBOT
# ============================================================

@app.delete("/api/robots/{rid}")
async def remove_robot(
    rid: str,
    user: str = Depends(user_dep)
):

    robot = get_robot(rid)

    await stop(robot)

    if robot.get("task"):

        robot["task"].cancel()

        await asyncio.gather(
            robot["task"],
            return_exceptions=True
        )

    await remove_robot_camera(rid)

    robots.pop(rid)

    persist()

    return {
        "ok": True
    }


# ============================================================
# CONNECT ROBOT
# ============================================================

@app.post("/api/robots/{rid}/connect")
async def connect(
    rid: str,
    user: str = Depends(user_dep)
):

    robot = get_robot(rid)

    if (
        robot.get("task")
        and not robot["task"].done()
    ):

        return public(robot)

    robot["status"] = "connecting"
    robot["last_error"] = None
    robot["data"] = {}
    robot["latency_ms"] = None

    robot["task"] = asyncio.create_task(
        ros_reader(rid)
    )

    return public(robot)


# ============================================================
# DISCONNECT ROBOT
# ============================================================

@app.post("/api/robots/{rid}/disconnect")
async def disconnect(
    rid: str,
    user: str = Depends(user_dep)
):

    robot = get_robot(rid)

    await stop(robot)

    if robot.get("task"):

        robot["task"].cancel()

        await asyncio.gather(
            robot["task"],
            return_exceptions=True
        )

        robot["task"] = None

    robot["status"] = "offline"
    robot["latency_ms"] = None

    async with lock:

        if lease["robot"] == rid:

            lease.update({
                "user": None,
                "robot": None,
                "until": 0
            })

    return public(robot)


# ============================================================
# ROBOT CONTROL
# ============================================================

@app.post("/api/robots/{rid}/control")
async def control(
    rid: str,
    data: Move,
    user: str = Depends(user_dep)
):

    robot = get_robot(rid)

    if robot["status"] != "connected":

        raise HTTPException(
            status_code=409,
            detail="Robô desligado; comando bloqueado"
        )

    async with lock:

        if (
            lease["until"] > time.monotonic()
            and (
                lease["user"] != user
                or lease["robot"] != rid
            )
        ):

            raise HTTPException(
                status_code=423,
                detail="Outro utilizador controla um robô. Aguarda a libertação do controlo."
            )

        lease.update({
            "user": user,
            "robot": rid,
            "until": time.monotonic() + 0.8
        })

    await publish(
        robot,
        "/cmd_vel",
        "geometry_msgs/msg/Twist",
        {
            "linear": {
                "x": data.linear,
                "y": 0,
                "z": 0
            },
            "angular": {
                "x": 0,
                "y": 0,
                "z": data.angular
            }
        }
    )

    CMD_VEL_COMMANDS.labels(robot_id=rid, robot_name=robot['name']).inc()
    if data.key:
        CONTROL_KEY_PRESSES.labels(robot_id=rid, robot_name=robot['name'], key=data.key).inc()

    return {
        "ok": True,
        "lease_ms": 800
    }


# ============================================================
# EMERGENCY STOP
# ============================================================

@app.post("/api/emergency-stop")
async def emergency(
    data: StopRequest,
    user: str = Depends(user_dep)
):

    if data.robot_id:

        targets = [
            get_robot(data.robot_id)
        ]

    else:

        targets = list(robots.values())

    async with lock:

        if (
            data.robot_id is None
            or lease["robot"] == data.robot_id
        ):

            lease.update({
                "user": None,
                "robot": None,
                "until": 0
            })

    for robot in targets:

        await stop(robot)

    return {
        "ok": True,
        "stopped": len(targets)
    }


# ============================================================
# CAMERA MODE (video <-> point cloud)
# ============================================================

@app.get("/api/robots/{rid}/camera-mode")
async def camera_mode_status(
    rid: str,
    user: str = Depends(user_dep)
):

    robot = get_robot(rid)

    return camera_status_public(robot)


@app.post("/api/robots/{rid}/camera-mode")
async def camera_mode(
    rid: str,
    data: CameraMode,
    user: str = Depends(user_dep)
):
    """
    Pede ao robô para trocar de modo. Devolve logo "switching"; a troca só
    está concluída quando o estado passar a "ready" (ver GET).
    """

    robot = get_robot(rid)

    expire_camera_switch(robot)

    status = camera_status_of(robot)

    if status["state"] == "switching":
        raise HTTPException(
            status_code=409,
            detail="Já há uma troca de câmara em curso"
        )

    # Uma transição anterior pode ter falhado depois de o robô recuperar para
    # o modo que já estava ativo. O gestor ignora pedidos idempotentes nesse
    # caso, portanto não haverá um novo estado "switching" para confirmar.
    if status.get("mode") == data.mode:
        status.update(state="ready", target=None, error=None)
        broadcast_camera_status(rid, robot)
        return camera_status_public(robot)

    previous = dict(status)

    status.update(
        state="switching",
        target=data.mode,
        error=None,
        acked=False,
        started_at=time.time()
    )

    try:
        await publish(
            robot,
            "/camera_mode",
            "std_msgs/msg/String",
            {
                "data": data.mode
            }
        )

    except Exception:
        status.clear()
        status.update(previous)
        raise

    broadcast_camera_status(rid, robot)

    return camera_status_public(robot)


@app.websocket("/ws/pointcloud")
async def pointcloud_socket(ws: WebSocket):

    token = ws.query_params.get("token", "")
    robot_id = ws.query_params.get("robot_id", "")

    try:
        claims(token)
    except HTTPException:
        await ws.close(code=4401)
        return

    if robot_id not in robots:
        await ws.close(code=4404)
        return

    await ws.accept()

    queue = asyncio.Queue(maxsize=1)
    pointcloud_listeners.setdefault(robot_id, set()).add(queue)

    try:
        while True:
            payload = await queue.get()
            await ws.send_bytes(payload)

    except (WebSocketDisconnect, RuntimeError):
        pass

    finally:
        pointcloud_listeners.get(robot_id, set()).discard(queue)

# ============================================================
# DASHBOARD WEBSOCKET
# ============================================================

@app.websocket("/ws")
async def telemetry(ws: WebSocket):

    token = ws.query_params.get("token", "")

    try:

        claims(token)

    except HTTPException:

        await ws.close(code=4401)

        return

    await ws.accept()

    queue = asyncio.Queue(maxsize=16)

    listeners.add(queue)

    try:

        # Send initial robot list

        await ws.send_json({
            "type": "snapshot",
            "robots": [
                public(robot)
                for robot in robots.values()
            ]
        })

        # Send telemetry updates

        while True:

            event = await queue.get()

            await ws.send_json(event)

    except (
        WebSocketDisconnect,
        RuntimeError
    ):

        pass

    finally:

        listeners.discard(queue)
