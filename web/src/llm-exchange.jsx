import React, {useEffect, useState} from "react";

const phases = {
  sending: "Передача запроса", receiving: "Получаю ответ", complete: "Завершено",
  http_error: "Ошибка HTTP", delivery_unknown: "Доставка неизвестна", partial: "Частичный ответ",
};

export function LlmExchange({thread, api, headers, close}) {
  const [attempts, setAttempts] = useState([]);
  const [turns, setTurns] = useState([]);
  const [choice, setChoice] = useState("");
  const [detail, setDetail] = useState(null);
  const [tab, setTab] = useState("request");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [more, setMore] = useState(false);
  const [turn, setTurn] = useState("");

  async function list(append = false) {
    setLoading(true);
    try {
      const result = await api("thread/exchange", {thread, after: append ? attempts.at(-1)?.id || 0 : 0});
      setAttempts(previous => append ? [...previous, ...result.attempts] : result.attempts);
      setTurns(result.turns);
      setMore(result.attempts.length === 40);
    } catch (failure) { setError(failure.message); }
    finally { setLoading(false); }
  }

  async function download() {
    try {
      const response = await fetch("/api/thread/exchange/export", {method: "POST", headers, body: JSON.stringify({thread})});
      if (!response.ok) throw new Error((await response.json()).error);
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = "Обмен с LLM.jsonl";
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (failure) { setError(failure.message); }
  }

  useEffect(() => { list(); }, [thread]);
  useEffect(() => {
    if (!choice) return;
    let current = true;
    const load = () => api("thread/exchange/detail", {thread, id: Number(choice)})
      .then(result => { if (current) setDetail(result); })
      .catch(failure => { if (current) setError(failure.message); });
    load();
    const timer = setInterval(load, 2500);
    return () => { current = false; clearInterval(timer); };
  }, [choice, thread]);

  const images = [];
  const request = detail && JSON.stringify(JSON.parse(detail.request_body), (_key, value) => {
    if (typeof value === "string" && /^data:image\/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$/.test(value)) {
      images.push(value);
      return "Изображение " + images.length;
    }
    return value;
  }, 2);
  const visible = attempts.filter(item => !turn || turn === item.turn);
  return <div className="shade"><section className="panel exchange-panel" role="dialog" aria-modal="true" aria-labelledby="exchange-title">
    <h2 id="exchange-title">Обмен с LLM</h2>
    <div className="buttons"><button type="button" onClick={() => list()} disabled={loading}>Обновить</button>
      <button type="button" onClick={download}>Скачать обмен</button><button type="button" onClick={close}>Закрыть</button></div>
    {error && <p className="bad" role="alert">{error}</p>}
    {turns.length > 0 && <label>Ход диалога<select value={turn} onChange={event => { setTurn(event.target.value); setChoice(""); setDetail(null); }}>
      <option value="">Все ходы</option>{turns.map((item, index) => <option key={item.id} value={item.id}>Ход {index + 1}</option>)}
    </select></label>}
    {visible.length > 0 ? <label>Попытка<select value={choice} onChange={event => { setChoice(event.target.value); setDetail(null); }}>
      <option value="">Выберите запрос</option>{visible.map(item => <option key={item.id} value={item.id}>
        {item.attempt}. {item.route} · {item.model} · {item.status || phases[item.phase]}
      </option>)}
    </select></label> : !loading && !more && <p>Обмен не записывался</p>}
    {more && <button type="button" onClick={() => list(true)} disabled={loading}>Показать ещё</button>}
    {detail && <>
      <p role="status">{phases[detail.phase] || detail.phase} {detail.status ? `· HTTP ${detail.status}` : ""} · {new Date(detail.time).toLocaleString()}</p>
      <div className="buttons" role="group" aria-label="Часть обмена">
        <button type="button" aria-pressed={tab === "request"} onClick={() => setTab("request")}>Запрос</button>
        <button type="button" aria-pressed={tab === "response"} onClick={() => setTab("response")}>Ответ</button>
      </div>
      <pre>{tab === "request" ? request : JSON.stringify(detail.response, null, 2)}</pre>
      {tab === "request" && images.map((src, index) => <img key={index} src={src} alt={`Отправленное изображение ${index + 1}`} />)}
    </>}
  </section></div>;
}
