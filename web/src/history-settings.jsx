import React, {useEffect, useState} from "react";

const mib = bytes => `${(bytes / 1048576).toLocaleString("ru-RU", {maximumFractionDigits: 2})} МиБ`;
const labels = {chats: "Чаты", exchange: "Обмен с LLM", exchange_images: "Снимки обмена", events: "События",
  attachments: "Вложения", artifacts: "Артефакты", vault: "Зашифрованные словари тегов"};

export function HistorySettings({api, onChanged}) {
  const [info, setInfo] = useState(null);
  const [limit, setLimit] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);
  useEffect(() => {
    api("history/storage").then(result => { setInfo(result); setLimit(String(result.limit_mib)); })
      .catch(error => setMessage({error: true, text: error.message}));
  }, [api]);

  async function update(action) {
    setBusy(true);
    setMessage(null);
    try {
      const result = await api("history/" + action, {limit_mib: Number(limit)});
      const next = result.storage || result;
      setInfo(next);
      setLimit(String(next.limit_mib));
      const text = action === "cleanup" ? `Удалено просроченных чатов ${result.removed}.` :
        action === "compact" ? `Размер базы изменился с ${mib(result.before)} до ${mib(result.after)}.` : "Лимит базы сохранён.";
      setMessage({text});
      onChanged();
    } catch (error) { setMessage({error: true, text: error.message}); }
    finally { setBusy(false); }
  }

  return <section className="chat-settings" aria-labelledby="storage-heading">
    <h3 id="storage-heading">История чатов</h3>
    {info && <>
      <form onSubmit={event => { event.preventDefault(); update("limit"); }}>
        <label>Максимальный размер базы, МиБ<input type="number" min="64" max={info.max_mib} value={limit}
          onChange={event => setLimit(event.target.value)} required /></label>
        <button type="submit" disabled={busy || Number(limit) === info.limit_mib}>Сохранить лимит</button>
      </form>
      <p>Файл базы {mib(info.physical_bytes)}. Временные журналы {mib(info.temporary_bytes)}.</p>
      <p>Занятые страницы {info.used_pages.toLocaleString("ru-RU")}. Свободные страницы {info.free_pages.toLocaleString("ru-RU")}.</p>
      {info.over_target && <p className="bad" role="status">Текущий размер выше установленного предела.</p>}
      {!info.over_target && info.warning && <p role="status">База приближается к установленному пределу.</p>}
      {info.breakdown && <details><summary>Разбивка по данным текущего подключения</summary><p>{info.breakdown_method === "dbstat"
        ? "Размер выделенных страниц SQLite." : "Приблизительный размер по длине значений."}</p>
        <ul>{Object.entries(info.breakdown).map(([key, size]) => <li key={key}>{labels[key]} · {mib(size)}</li>)}</ul>
      </details>}
      <div className="buttons"><button type="button" onClick={() => update("cleanup")} disabled={busy}>Очистить архив</button>
        <button type="button" onClick={() => update("compact")} disabled={busy}>Уменьшить файл</button></div>
    </>}
    {message && <p className={message.error ? "bad" : "good"} role={message.error ? "alert" : "status"}>{message.text}</p>}
  </section>;
}
