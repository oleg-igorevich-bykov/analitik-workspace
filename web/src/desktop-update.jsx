import React, {useEffect, useRef, useState} from "react";
import {Icon} from "./icons.jsx";

const formatNumber = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1});

function formatBytes(bytes) {
  if (bytes >= 1024 ** 2) return `${formatNumber.format(bytes / 1024 ** 2)} МиБ`;
  if (bytes >= 1024) return `${formatNumber.format(bytes / 1024)} КиБ`;
  return `${formatNumber.format(bytes)} байт`;
}

const statusLabels = {
  available: "Доступно обновление",
  downloading: "Скачивание",
  verifying: "Проверяем обновление",
  ready: "Обновление готово",
  error: "Не удалось обновить",
};

function send(action) {
  window.chrome?.webview?.postMessage(`desktop-update:${action}`);
}

export function useDesktopUpdate(uiReady) {
  const [update, setUpdate] = useState(null);
  const [expanded, setExpanded] = useState(false);
  const bridge = window.chrome?.webview;
  useEffect(() => {
    if (!bridge) return;
    const receive = ({data}) => {
      if (data?.type !== "desktop-update") return;
      setUpdate(data);
      if (data.status === "none" || data.status === "installed") setExpanded(false);
    };
    bridge.addEventListener("message", receive);
    bridge.postMessage("desktop-update:get-state");
    return () => bridge.removeEventListener("message", receive);
  }, [bridge]);
  useEffect(() => {
    if (uiReady) bridge?.postMessage("desktop-update:ui-ready");
  }, [bridge, uiReady]);
  return {update, expanded, setExpanded};
}

export function DesktopUpdate({update, expanded, setExpanded, busy}) {
  const statusButton = useRef(null);
  const status = update?.status;
  if (status === "installed") {
    return <button type="button" role="link" className="release-notes" onClick={() => send("release-notes")}>
      Версия обновлена до {update.version} · Что нового <Icon name="external" />
    </button>;
  }
  if (!Object.hasOwn(statusLabels, status)) return null;

  const {version, receivedBytes, totalBytes, message} = update;
  const percent = status === "available" ? 0 : status === "verifying" ? 100 : update.percent;
  const showProgress = ["available", "downloading", "verifying"].includes(status);
  const received = formatBytes(receivedBytes);
  const progress = percent == null ? received : `${percent}%`;
  const label = status === "downloading" ? `${statusLabels[status]} · ${progress}` : statusLabels[status];

  return <div className="desktop-update">
    <button ref={statusButton} type="button" className="update-status" aria-expanded={expanded}
      aria-controls="desktop-update-details" onClick={() => setExpanded(!expanded)}>
      <span role="status">{label}</span><Icon name="chevron-down" />
    </button>
    {status === "ready" && <div className="update-actions">
      <button type="button" className="primary" disabled={busy} onClick={() => send("restart")}>
        Перезапустить для обновления
      </button>
    </div>}
    <div id="desktop-update-details" className="update-details" hidden={!expanded}>
      {version && <p>Версия {version}</p>}
      {showProgress && <>
        <progress max={100} value={percent ?? undefined} aria-label="Загрузка обновления" />
        <p>{status === "downloading"
          ? [received, totalBytes != null && `из ${formatBytes(totalBytes)}`, percent != null && `· ${progress}`].filter(Boolean).join(" ")
          : progress}</p>
      </>}
      {status === "verifying" && <p>Проверяем целостность и подпись пакета.</p>}
      {message && <p role="status">{message}</p>}
      {status === "ready" && busy && !message && <p>Перезапустите приложение после завершения текущей операции.</p>}
      <div className="update-actions">
        {status === "error" && <button type="button" onClick={() => send("retry")}>Повторить</button>}
        <button type="button" onClick={() => {setExpanded(false);statusButton.current?.focus();}}>Закрыть</button>
      </div>
    </div>
  </div>;
}
