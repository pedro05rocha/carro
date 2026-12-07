import { useCallback, useEffect, useRef, useState } from "react";

const LABELS = { video: "Vídeo", pointcloud: "Point cloud" };

/**
 * Botões Vídeo / Point cloud para um robô.
 * Props:
 *   robotId       - id do robô no backend
 *   token         - JWT do login (o backend exige Authorization: Bearer)
 *   apiUrl        - base da API (por omissão, a mesma origem)
 *   onModeChange  - chamado só quando o robô confirmou o novo modo ("ready")
 */
export default function CameraModeToggle({ robotId, token, apiUrl = "", onModeChange }) {
  const [status, setStatus] = useState({ state: "unknown", mode: null, target: null, error: null });
  const [elapsed, setElapsed] = useState(0);
  const [requestError, setRequestError] = useState(null);
  const lastNotified = useRef(null);

  const url = `${apiUrl}/api/robots/${robotId}/camera-mode`;
  const headers = { Authorization: `Bearer ${token}`, "Content-Type": "application/json" };
  const switching = status.state === "switching";

  const refresh = useCallback(async () => {
    try {
      const res = await fetch(url, { headers });
      if (res.ok) setStatus(await res.json());
    } catch {
      /* falha de rede: tenta outra vez no próximo ciclo */
    }
  }, [url, token]); // eslint-disable-line react-hooks/exhaustive-deps

  // Estado inicial
  useEffect(() => {
    refresh();
  }, [refresh]);

  // Enquanto o robô está a trocar: consulta o estado e conta os segundos
  useEffect(() => {
    if (!switching) {
      setElapsed(0);
      return undefined;
    }
    const poll = setInterval(refresh, 1000);
    const tick = setInterval(() => setElapsed((s) => s + 1), 1000);
    return () => {
      clearInterval(poll);
      clearInterval(tick);
    };
  }, [switching, refresh]);

  // A vista só muda quando o modo está confirmado
  useEffect(() => {
    if (status.state === "ready" && status.mode && status.mode !== lastNotified.current) {
      lastNotified.current = status.mode;
      onModeChange?.(status.mode);
    }
  }, [status, onModeChange]);

  async function switchTo(mode) {
    if (switching || (status.state === "ready" && status.mode === mode)) return;
    setRequestError(null);
    try {
      const res = await fetch(url, { method: "POST", headers, body: JSON.stringify({ mode }) });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.detail || `Erro ${res.status}`);
      setStatus(body);
    } catch (e) {
      setRequestError(e.message);
    }
  }

  const error = requestError || (status.state === "error" ? status.error : null);

  return (
    <div className="camera-mode-toggle">
      <div role="group" aria-label="Modo da câmara">
        {Object.entries(LABELS).map(([key, label]) => (
          <button
            key={key}
            type="button"
            disabled={switching}
            aria-pressed={status.state === "ready" && status.mode === key}
            onClick={() => switchTo(key)}
            style={{ fontWeight: status.mode === key ? "bold" : "normal", marginRight: 8 }}
          >
            {label}
          </button>
        ))}
      </div>

      {switching && (
        <p role="status">
          A trocar{status.target ? ` para ${LABELS[status.target]}` : ""}… ({elapsed}s) — pode
          demorar alguns segundos.
        </p>
      )}
      {error && <p role="alert">Não foi possível trocar: {error}</p>}
    </div>
  );
}
