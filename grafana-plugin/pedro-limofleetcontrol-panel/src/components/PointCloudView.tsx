import React, { useEffect, useRef, useState } from 'react';
import * as THREE from 'three';

const API = `${window.location.protocol}//${window.location.hostname}:8000`;
const WS = API.replace(/^http/, 'ws');
const MAX_POINTS = 40000;

type LaserScan = {
  ranges?: number[];
  angle_min?: number;
  angle_increment?: number;
  range_min?: number;
  range_max?: number;
};

type Props = { token: string; robotId: string; scan?: LaserScan };

export const PointCloudView: React.FC<Props> = ({ token, robotId, scan }) => {
  const mountRef = useRef<HTMLDivElement>(null);
  const [count, setCount] = useState(0);
  const [lidarCount, setLidarCount] = useState(0);
  const [source, setSource] = useState<'depth' | 'lidar' | null>(null);
  const [connection, setConnection] = useState<'connecting' | 'live' | 'closed' | 'error'>('connecting');
  const scanRef = useRef(scan);
  const drawLidarRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    scanRef.current = scan;
    drawLidarRef.current?.();
  }, [scan]);

  useEffect(() => {
    const mount = mountRef.current;
    if (!mount) {
      return undefined;
    }
    setCount(0);
    setSource(null);
    setConnection('connecting');

    // --- cena ---
    const renderer = new THREE.WebGLRenderer({ antialias: true });
    renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.5));
    renderer.setClearColor(0x05080c, 1);
    renderer.domElement.style.display = 'block';
    renderer.domElement.style.touchAction = 'none';
    mount.appendChild(renderer.domElement);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(55, 1, 0.05, 100);

    const grid = new THREE.GridHelper(10, 20, 0x2a6f7f, 0x16303a);
    grid.position.y = -0.3;
    scene.add(grid);
    scene.add(new THREE.AxesHelper(0.3));

    const positions = new Float32Array(MAX_POINTS * 3);
    const geometry = new THREE.BufferGeometry();
    const posAttr = new THREE.BufferAttribute(positions, 3);
    geometry.setAttribute('position', posAttr);
    geometry.setDrawRange(0, 0);
    // Let the GPU color points by depth, avoiding one THREE.Color/setHSL
    // calculation per point on every incoming camera frame.
    const material = new THREE.ShaderMaterial({
      uniforms: {
        uPointSize: { value: 0.02 * Math.min(window.devicePixelRatio || 1, 1.5) },
      },
      vertexShader: `
        uniform float uPointSize;
        varying float vDepth;
        void main() {
          // Near obstacles should stand out red, with farther points moving
          // through yellow/green to blue.
          vDepth = position.z;
          vec4 mvPosition = modelViewMatrix * vec4(position, 1.0);
          gl_PointSize = clamp(uPointSize * 300.0 / max(-mvPosition.z, 0.1), 1.0, 5.0);
          gl_Position = projectionMatrix * mvPosition;
        }
      `,
      fragmentShader: `
        varying float vDepth;
        void main() {
          vec2 centered = gl_PointCoord - vec2(0.5);
          if (dot(centered, centered) > 0.25) discard;
          float t = 1.0 - clamp((vDepth - 0.05) / 3.95, 0.0, 1.0);
          vec3 color = clamp(vec3(
            1.5 - abs(4.0 * t - 3.0),
            1.5 - abs(4.0 * t - 2.0),
            1.5 - abs(4.0 * t - 1.0)
          ), 0.0, 1.0);
          gl_FragColor = vec4(color, 1.0);
        }
      `,
    });
    const cloud = new THREE.Points(geometry, material);
    cloud.frustumCulled = false;

    const lidarPositions = new Float32Array(MAX_POINTS * 3);
    const lidarGeometry = new THREE.BufferGeometry();
    const lidarPosAttr = new THREE.BufferAttribute(lidarPositions, 3);
    lidarGeometry.setAttribute('position', lidarPosAttr);
    lidarGeometry.setDrawRange(0, 0);
    const lidarMaterial = new THREE.PointsMaterial({
      color: 0x4de8f2,
      size: 0.035,
      sizeAttenuation: true,
      depthWrite: false,
    });
    const lidarCloud = new THREE.Points(lidarGeometry, lidarMaterial);
    lidarCloud.frustumCulled = false;

    // A câmara Orbbec usa x para a direita, y para baixo e z em frente.
    // Rodar 180º em x deixa o y para cima e a frente em -z (a direção do three.js).
    const group = new THREE.Group();
    group.rotation.x = Math.PI;
    group.add(cloud);
    group.add(lidarCloud);
    scene.add(group);

    // Keep the small vehicle pose marker and forward arrow as a spatial
    // reference, without the separate text label.
    const carMarker = new THREE.Mesh(
      new THREE.SphereGeometry(0.075, 20, 16),
      new THREE.MeshBasicMaterial({ color: 0xffc857, depthTest: false })
    );
    carMarker.renderOrder = 2;
    scene.add(carMarker);

    const forwardArrow = new THREE.ArrowHelper(
      new THREE.Vector3(0, 0, -1),
      new THREE.Vector3(0, 0, -0.02),
      0.68,
      0x4de8f2,
      0.18,
      0.12
    );
    forwardArrow.line.material.depthTest = false;
    forwardArrow.cone.material.depthTest = false;
    forwardArrow.renderOrder = 3;
    scene.add(forwardArrow);

    // --- câmara orbital (sem dependências extra) ---
    const target = new THREE.Vector3(0, 0, -1.5);
    const home = { yaw: 0, pitch: 0.25, dist: 3 };
    const view = { ...home };
    let dirty = false;
    let frame = 0;
    const scheduleRender = () => {
      if (frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        if (!dirty) return;
        dirty = false;
        renderer.render(scene, camera);
      });
    };
    let lastDepthFrame = 0;
    let lastLidarUiUpdate = 0;

    const drawLidar = () => {
      const current = scanRef.current;
      const ranges = current?.ranges;
      if (!ranges?.length) {
        lidarGeometry.setDrawRange(0, 0);
        dirty = true;
        scheduleRender();
        setLidarCount(0);
        if (!lastDepthFrame || Date.now() - lastDepthFrame >= 2500) {
          setCount(0);
          setSource(null);
        }
        return;
      }

      const angleMin = current.angle_min ?? 0;
      const angleIncrement = current.angle_increment ?? 0;
      const rangeMin = current.range_min ?? 0.05;
      const rangeMax = current.range_max ?? 30;
      let n = 0;
      for (let i = 0; i < ranges.length && n < MAX_POINTS; i++) {
        const distance = ranges[i];
        if (!Number.isFinite(distance) || distance < rangeMin || distance > rangeMax) continue;
        const angle = angleMin + i * angleIncrement;
        // ROS LaserScan: +x forward and +y left; scene points forward along -z.
        lidarPositions[n * 3] = -distance * Math.sin(angle);
        lidarPositions[n * 3 + 1] = 0;
        lidarPositions[n * 3 + 2] = distance * Math.cos(angle);
        n++;
      }
      lidarPosAttr.needsUpdate = true;
      lidarGeometry.setDrawRange(0, n);
      dirty = true;
      scheduleRender();
      const now = Date.now();
      if (now - lastLidarUiUpdate >= 500) {
        lastLidarUiUpdate = now;
        setLidarCount(n);
        if (!lastDepthFrame || now - lastDepthFrame >= 2500) {
          setCount(n);
          setSource(n ? 'lidar' : null);
        }
      }
    };
    drawLidarRef.current = drawLidar;
    drawLidar();

    const place = () => {
      const cp = Math.cos(view.pitch);
      camera.position.set(
        target.x + view.dist * Math.sin(view.yaw) * cp,
        target.y + view.dist * Math.sin(view.pitch),
        target.z + view.dist * Math.cos(view.yaw) * cp
      );
      camera.lookAt(target);
      dirty = true;
      scheduleRender();
    };

    let dragging = false;
    let lastX = 0;
    let lastY = 0;
    const canvas = renderer.domElement;
    const onDown = (e: PointerEvent) => {
      dragging = true;
      lastX = e.clientX;
      lastY = e.clientY;
      canvas.setPointerCapture(e.pointerId);
    };
    const onMove = (e: PointerEvent) => {
      if (!dragging) {
        return;
      }
      view.yaw -= (e.clientX - lastX) * 0.008;
      view.pitch = Math.max(-1.4, Math.min(1.4, view.pitch + (e.clientY - lastY) * 0.008));
      lastX = e.clientX;
      lastY = e.clientY;
      place();
    };
    const onUp = () => {
      dragging = false;
    };
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      view.dist = Math.max(0.5, Math.min(15, view.dist * (e.deltaY > 0 ? 1.1 : 0.9)));
      place();
    };
    const onReset = () => {
      Object.assign(view, home);
      place();
    };
    canvas.addEventListener('pointerdown', onDown);
    canvas.addEventListener('pointermove', onMove);
    canvas.addEventListener('pointerup', onUp);
    canvas.addEventListener('pointercancel', onUp);
    canvas.addEventListener('wheel', onWheel, { passive: false });
    canvas.addEventListener('dblclick', onReset);

    // --- tamanho ---
    const resize = () => {
      const w = mount.clientWidth || 1;
      const h = mount.clientHeight || 1;
      renderer.setSize(w, h);
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      dirty = true;
      scheduleRender();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(mount);
    resize();
    place();

    // --- dados do backend: Float32 little-endian, x y z intercalados (metros) ---
    const socket = new WebSocket(
      `${WS}/ws/pointcloud?robot_id=${encodeURIComponent(robotId)}&token=${encodeURIComponent(token)}`
    );
    socket.binaryType = 'arraybuffer';
    let active = true;
    let lastUiUpdate = 0;
    socket.onopen = () => {
      if (active) setConnection('live');
    };
    socket.onmessage = event => {
      if (!(event.data instanceof ArrayBuffer)) {
        return;
      }
      try {
        const data = new Float32Array(event.data);
        const n = Math.min(Math.floor(data.length / 3), MAX_POINTS);
        if (!n) return;
        lastDepthFrame = Date.now();
        positions.set(data.subarray(0, n * 3));
        posAttr.needsUpdate = true;
        geometry.setDrawRange(0, n);
        dirty = true;
        scheduleRender();
        const now = Date.now();
        if (now - lastUiUpdate >= 500) {
          lastUiUpdate = now;
          setCount(n);
          setSource('depth');
        }
        if (active) setConnection('live');
      } catch {
        if (active) setConnection('error');
      }
    };
    socket.onerror = () => {
      if (active) setConnection('error');
    };
    socket.onclose = () => {
      if (active) setConnection('closed');
    };

    return () => {
      active = false;
      drawLidarRef.current = null;
      socket.close();
      cancelAnimationFrame(frame);
      observer.disconnect();
      canvas.removeEventListener('pointerdown', onDown);
      canvas.removeEventListener('pointermove', onMove);
      canvas.removeEventListener('pointerup', onUp);
      canvas.removeEventListener('pointercancel', onUp);
      canvas.removeEventListener('wheel', onWheel);
      canvas.removeEventListener('dblclick', onReset);
      geometry.dispose();
      lidarGeometry.dispose();
      material.dispose();
      lidarMaterial.dispose();
      carMarker.geometry.dispose();
      (carMarker.material as THREE.Material).dispose();
      forwardArrow.line.geometry.dispose();
      forwardArrow.cone.geometry.dispose();
      (forwardArrow.line.material as THREE.Material).dispose();
      (forwardArrow.cone.material as THREE.Material).dispose();
      renderer.dispose();
      if (canvas.parentElement === mount) {
        mount.removeChild(canvas);
      }
    };
  }, [token, robotId]);

  return (
    <div ref={mountRef} style={{ position: 'absolute', top: 0, left: 0, right: 0, bottom: 0, overflow: 'hidden' }}>
      <div
        style={{
          position: 'absolute',
          left: 12,
          bottom: 10,
          zIndex: 1,
          pointerEvents: 'none',
          fontSize: 11,
          letterSpacing: '.08em',
          color: '#8fb3bd',
        }}
      >
        {count
          ? `${source === 'lidar' ? 'LIDAR 2D · PROFUNDIDADE DA CÂMARA INDISPONÍVEL' : 'POINT CLOUD 3D'} · ${count.toLocaleString('pt-PT')} PONTOS${source === 'depth' && lidarCount ? ` · LIDAR 2D ${lidarCount.toLocaleString('pt-PT')} FEIXES` : ''} · arrasta para rodar, roda para zoom, duplo clique repõe`
          : connection === 'connecting'
            ? 'A LIGAR À NUVEM DE PONTOS…'
            : connection === 'error'
              ? 'ERRO NA LIGAÇÃO DA NUVEM · confirma backend e robô'
              : connection === 'closed'
                ? 'LIGAÇÃO DA NUVEM TERMINADA · volta a selecionar o modo'
                : 'LIGADO · À ESPERA DE POINT CLOUD DO ROBÔ…'}
      </div>
    </div>
  );
};
