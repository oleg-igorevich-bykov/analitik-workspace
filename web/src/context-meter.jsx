import React from "react";
import {Icon} from "./icons.jsx";
import "./context-meter.css";

const number = new Intl.NumberFormat("ru-RU");
export const windowSources = {
  provider: "Лимит сообщает API модели.",
  catalog: "Лимит из документации провайдера.",
  fallback: "Провайдер не сообщил лимит. Используется запасное окно.",
  manual: "Лимит задан вручную.",
};
const sourceLabels = {
  estimate: "Оценка приложения с запасом для текста и изображений.",
  tokenizer: "Подсчёт токенизатора модели перед отправкой.",
  provider: "Фактические входные токены по статистике провайдера.",
};

export function ContextMeter({usage, profile}) {
  const windowSize = usage?.window ?? profile.context_window;
  const reserve = usage?.reserve ?? profile.response_reserve;
  const input = usage?.input ?? 0;
  const budget = windowSize - reserve;
  const occupied = Math.min(input, budget);
  const free = budget - occupied;
  const percent = Math.round(input / windowSize * 100);
  const label = usage
    ? `Контекст · ${usage.source === "estimate" ? "≈" : ""}${number.format(input)} из ${number.format(windowSize)} · ${percent}%`
    : `Окно контекста · ${number.format(windowSize)} токенов`;
  const reserveLabel = `Резерв на ответ — ${number.format(reserve)} токенов.`;
  const source = sourceLabels[usage?.source];
  const windowSource = windowSources[usage?.window_source ?? profile.context_source];
  return <div className="context-meter">
    <details>
      <summary title={[windowSource, source, reserveLabel].filter(Boolean).join(" ")}>
        <Icon name="layers" />
        <span className="context-label" role="status">{label}</span>
        {usage?.compression && <span className="context-compression">
          Сжато {number.format(usage.compression.before)} → {number.format(usage.compression.after)}
        </span>}
      </summary>
      <div className="context-details">
        {windowSource && <span>{windowSource}</span>}
        {source && <span>{source}</span>}
        {usage && <span>Свободно во входном бюджете — {number.format(free)} токенов.</span>}
        <span>{reserveLabel}</span>
        {usage?.blocked && <span>Входной бюджет превышен.</span>}
      </div>
    </details>
    <div className="context-track" aria-hidden="true">
      <span className={usage?.blocked ? "context-used context-over" : "context-used"} style={{flexGrow: occupied}} />
      <span className="context-free" style={{flexGrow: free}} />
      <span className="context-reserve" style={{flexGrow: reserve}} />
    </div>
  </div>;
}
