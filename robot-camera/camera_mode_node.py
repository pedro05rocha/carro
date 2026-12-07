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
