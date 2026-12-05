import React from "react";
import {Icon} from "./icons.jsx";

const operationNames = {
  create: "Создание объекта",
  update: "Изменение объекта",
  post: "Проведение документа",
};

const statusNames = {
  pending: "Ожидает решения",
  applying: "Запись выполняется",
  applied: "Записано",
  cancelled: "Отменено",
  stale: "Данные изменились",
  rejected: "Запись отклонена",
  unknown: "Исход неизвестен",
  reviewed: "Исход проверен пользователем",
  superseded: "Подготовлено новое предложение",
};

function valueOf(fields, key) {
  if (!Object.hasOwn(fields, key)) return "—";
  if (fields[key] === null) return "Пустое значение";
  if (fields[key] === true) return "Да";
  if (fields[key] === false) return "Нет";
  return JSON.stringify(fields[key]);
}

function Values({item}) {
  const showBefore = item.operation !== "create";
  const current = item.inspection?.exists ? item.inspection.current : null;
  const fields = new Set([...Object.keys(item.before), ...Object.keys(item.after), ...Object.keys(current || {})]);
  return fields.size > 0 && <div className="write-values">
    <table>
      <thead><tr><th>Реквизит</th>{showBefore && <th>До</th>}<th>После</th>{current && <th>Сейчас в 1С</th>}</tr></thead>
      <tbody>{[...fields].map(key => <tr key={key}>
        <th scope="row">{key}</th>
        {showBefore && <td>{valueOf(item.before, key)}</td>}
        <td>{valueOf(item.after, key)}</td>
        {current && <td>{valueOf(current, key)}</td>}
      </tr>)}</tbody>
    </table>
  </div>;
}

function Proposal({item, disabled, ready, busy, onDecision}) {
  const pending = item.status === "pending";
  const unknown = item.status === "unknown";
  const working = busy?.id === item.id;
  const operation = item.operation === "post" && item.before.Проведен === true
    ? "Перепроведение документа" : operationNames[item.operation];
  return <details className="write-card" open={(pending || unknown) || undefined}>
    <summary><Icon name="database" />{operation} <span>{statusNames[item.status]}</span></summary>
    <div className="write-details">
      <dl>
        <dt>База</dt><dd>{item.base} <span className="write-target">{item.target}</span></dd>
        <dt>Объект</dt><dd>{item.label && <strong>{item.label} · </strong>}{item.object}<code>{item.ref}</code></dd>
        <dt>Количество</dt><dd>{item.count}</dd>
        <dt>Пользователь 1С</dt><dd>{item.user || "Без имени"}</dd>
      </dl>
      <Values item={item} />
      {item.operation === "create" && pending && <p>Незаполненные стандартные реквизиты назначит 1С по правилам базы.</p>}
      {item.inspection?.exists === false && <p>В момент проверки объект отсутствовал в базе.</p>}
      {item.inspection && unknown && <p>{item.retry_available
        ? "Проверка показала исходное состояние. Для записи можно запросить новое предложение."
        : "Проверка показывает текущие данные. Исход первоначальной записи неизвестен."}</p>}
      {item.cancel_only && <p>Вы вошли под другим пользователем 1С. Для подтверждения войдите как {item.user || "пользователь исходного предложения"}.</p>}
      {item.message && <p>{item.message}</p>}
      {pending && <div className="write-actions">
        {!item.cancel_only && <button type="button" disabled={disabled || !ready} onClick={() => onDecision(item.id, "confirm")} className="primary">
          <Icon name="check" />{working && busy.action === "confirm" ? "Записываю…" : "Подтвердить запись"}
        </button>}
        <button type="button" disabled={disabled} onClick={() => onDecision(item.id, "cancel")}>
          <Icon name="x" />Отмена
        </button>
      </div>}
      {unknown && <div className="write-actions">
        <button type="button" disabled={disabled || !ready} onClick={() => onDecision(item.id, "inspect")}>
          <Icon name="refresh" />{working && busy.action === "inspect" ? "Проверяю…" : "Проверить состояние в 1С"}
        </button>
        {item.inspection && <button type="button" disabled={disabled} onClick={() => onDecision(item.id, "close_inspection")}>
          <Icon name="check" />Завершить проверку
        </button>}
      </div>}
    </div>
  </details>;
}

export function WriteProposals({items, ...controls}) {
  if (!items.length) return null;
  return <section className="write-proposals" aria-label="Запись в 1С">
    {[...items].reverse().map(item => <Proposal key={item.id} item={item} {...controls} />)}
  </section>;
}
