import React, {createContext, useContext, useEffect, useEffectEvent, useMemo, useRef, useState} from "react";
import {createRoot} from "react-dom/client";
import {AssistantRuntimeProvider, ThreadPrimitive, MessagePrimitive, ComposerPrimitive,
  ActionBarPrimitive, useAuiState, useLocalRuntime} from "@assistant-ui/react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {Icon, IconField} from "./icons.jsx";
import {ContextMeter, windowSources} from "./context-meter.jsx";
import {DesktopUpdate, useDesktopUpdate} from "./desktop-update.jsx";
import {WriteProposals} from "./write-proposals.jsx";
import appIcon from "./assets/app.ico";
import "./style.css";

const token = document.querySelector('meta[name="workspace"]').content;
const headers = {"Content-Type": "application/json", "X-Workspace": token};
const toolLabels = {
  rlm_projects: "Список проектов в индексе", rlm_start: "Открытие индекса main", rlm_help: "Описание поиска",
  rlm_execute: "Поиск по коду и метаданным", rlm_end: "Закрытие сеанса индекса",
  get_metadata: "Чтение метаданных 1С", execute_query: "Чтение данных 1С",
  propose_1c_change: "Предложение записи в 1С",
  create_word: "Создание документа Word", create_excel: "Создание книги Excel",
  create_chart: "Построение диаграммы", create_flowchart: "Построение блок-схемы", create_table: "Подготовка таблицы",
};
const ChatContext = createContext(null);
const screenshotExtensions = new Map([["image/png", "png"], ["image/jpeg", "jpg"], ["image/webp", "webp"]]);

function notifyDesktop(event) {
  if (event.kind === "done") window.chrome?.webview?.postMessage("task-done");
  if (event.kind === "paused" && /^(Использовано \d+ вызовов инструментов|Исчерпан лимит сеанса RLM)/.test(event.message)) {
    window.chrome?.webview?.postMessage("task-limit");
  }
}

async function api(path, data = {}) {
  const response = await fetch("/api/" + path, {method: "POST", headers, body: JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

const Text = ({text}) => <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
  a: ({children, href}) => /^https?:\/\//i.test(href || "")
    ? <a href={href} target="_blank" rel="noreferrer">{children}<Icon name="external" className="link-icon" /></a> : <span>{children}</span>,
}}>{text}</Markdown>;

function DataTable({headers: columns, rows, row_count}) {
  return <div className="table-preview">
    <table><thead><tr>{columns.map((value,i)=><th scope="col" key={i}>{value}</th>)}</tr></thead>
      <tbody>{rows.map((row,i)=><tr key={i}>{row.map((value,j)=>
        <td key={j} className={typeof value === "number" ? "numeric" : ""}>{value == null ? "" : String(value)}</td>)}</tr>)}</tbody>
    </table>
    {row_count > rows.length && <p className="muted">В предпросмотре {rows.length} из {row_count} строк.</p>}
  </div>;
}

function ArtifactImage({id, title}) {
  const {thread} = useContext(ChatContext);
  const [preview,setPreview] = useState("");
  const [error,setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    let url;
    fetch("/api/artifact", {method:"POST",headers,body:JSON.stringify({thread,id}),signal:abort.signal})
      .then(async response=>{
        if (!response.ok) throw new Error((await response.json()).error);
        const blob = await response.blob();
        if (!abort.signal.aborted) {
          url = URL.createObjectURL(blob);
          setPreview(url);
        }
      })
      .catch(e=>{if (!abort.signal.aborted) setError(e.message);});
    return () => {abort.abort();if(url)URL.revokeObjectURL(url);};
  },[thread,id]);
  return error ? <p className="bad" role="alert">{error}</p> :
    preview ? <img className="artifact-image" src={preview} alt={title} /> : <p className="muted">Загружаю предпросмотр…</p>;
}

function ArtifactCard({item}) {
  const {thread} = useContext(ChatContext);
  const [error,setError] = useState("");
  const [opening,setOpening] = useState(false);
  const openLabel = {docx:"Открыть в Word",xlsx:"Открыть в Excel",png:"Открыть изображение"}[item.format];
  async function open() {
    setError("");setOpening(true);
    try {await api("artifact/open",{thread,id:item.artifact_id});}
    catch(e){setError(e.message);}
    finally{setOpening(false);}
  }
  return <section className="artifact-card" aria-label={item.title}>
    <div className="artifact-header"><div>
      <strong>{item.title}</strong>
      {item.filename && <span className="muted">{item.filename}</span>}
    </div>{openLabel && <button type="button" onClick={open} disabled={opening}>
      <Icon name={opening ? "clock" : "external"} />{openLabel}</button>}</div>
    {error && <p className="bad" role="alert">{error}</p>}
    {item.format === "table" && <DataTable headers={item.headers} rows={item.rows} />}
    {item.format === "png" && <ArtifactImage id={item.artifact_id} title={item.title} />}
    {item.format === "docx" && <details className="artifact-preview"><summary><Icon name="file" />Предпросмотр Word</summary>
      {item.preview.map((block,i)=>{
        if (block.kind==="table") return <DataTable key={i} {...block} />;
        if (block.kind==="image") return <figure key={i}><ArtifactImage id={block.artifact_id} title={block.text||"Схема в документе"} />
          {block.text && <figcaption>{block.text}</figcaption>}</figure>;
        if (block.kind==="heading") return <h3 key={i}>{block.text}</h3>;
        return <p key={i}>{block.text}</p>;
      })}
    </details>}
    {item.format === "xlsx" && <details className="artifact-preview"><summary><Icon name="table" />Предпросмотр Excel</summary>
      {item.preview.map(sheet=><section key={sheet.name}>
        <h3>{sheet.name}</h3>
        {sheet.artifact_id ? <ArtifactImage id={sheet.artifact_id} title={sheet.name} /> : <DataTable {...sheet} />}
        {!!sheet.chart_count && <p className="muted">Редактируемых диаграмм на листе: {sheet.chart_count}</p>}
      </section>)}
    </details>}
  </section>;
}

function Tool({toolName, toolCallId, args, result, isError, status}) {
  const {thread} = useContext(ChatContext);
  const [full,setFull] = useState(null);
  const [loading,setLoading] = useState(false);
  const [error,setError] = useState("");
  async function openResult() {
    setLoading(true);setError("");
    try {setFull(await api("thread/result", {thread,id:toolCallId}));}
    catch(e){setError(e.message);}
    finally{setLoading(false);}
  }
  if (toolName.startsWith("create_") && result?.artifact) return <ArtifactCard item={result.artifact} />;
  const finished = result !== undefined;
  return <details className="tool">
    <summary><Icon name="settings" className="tool-icon" />{toolLabels[toolName] || toolName}
      <span className={isError ? "bad" : "tool-status"}>
        <Icon name={isError ? "alert" : finished ? "check" : status?.type === "running" ? "clock" : "stop"} />
        {isError ? "Ошибка" : finished ? "Готово" :
        status?.type === "running" ? "Выполняется…" : "Остановлено"}</span>
      <Icon name="chevron-down" className="disclosure-icon" />
    </summary>
    <div className="tool-body"><strong>{toolName}</strong><pre>{JSON.stringify(args, null, 2)}</pre>
      {finished && <pre>{JSON.stringify(full ? full.result : result, null, 2)}</pre>}
      {finished && toolCallId && !full && <button type="button" disabled={loading} onClick={openResult}>
        <Icon name="file" />{loading ? "Открываю…" : "Полный результат из журнала"}
      </button>}
      {error && <p className="bad" role="alert">{error}</p>}
    </div>
  </details>;
}

function UserMessage() {
  const {posted} = useContext(ChatContext);
  const id = useAuiState(s=>s.message.id);
  return <MessagePrimitive.Root className="message user"><MessagePrimitive.Parts components={{Text}} />
    {posted[id]?.length > 0 && <ul className="file-chips" aria-label="Вложения">
      {posted[id].map(file=><li key={file.id}><Icon name="paperclip" />{file.name}</li>)}
    </ul>}
  </MessagePrimitive.Root>;
}

function AssistantMessage() {
  return <MessagePrimitive.Root className="message assistant">
    <MessagePrimitive.Parts components={{Text, tools: {Fallback: Tool}}} />
    <MessagePrimitive.Error><span className="bad">Ответ прерван. Подробности приведены в сообщении.</span></MessagePrimitive.Error>
    <ActionBarPrimitive.Root className="message-actions"><ActionBarPrimitive.Copy>
      <Icon name="copy" />Копировать</ActionBarPrimitive.Copy></ActionBarPrimitive.Root>
  </MessagePrimitive.Root>;
}

function Chat({thread, initial, onDone, onRunning, onReconnect, locked, conversationRef, modelOpen,
               usage, profile, onUsage, changeModel, modelLocked}) {
  const textKey = `analitik-draft-text:${thread}`;
  const filesKey = `analitik-draft-files:${thread}`;
  const [draft,setDraft] = useState(() => JSON.parse(sessionStorage.getItem(filesKey) ?? "[]"));
  const [posted,setPosted] = useState({});
  const [uploading,setUploading] = useState(false);
  const [uploadError,setUploadError] = useState("");
  const [dragging,setDragging] = useState(false);
  const draftRef = useRef(draft);
  const fileInput = useRef(null);
  const uploadingRef = useRef(false);
  const updateDraft = list => {
    draftRef.current = list;
    setDraft(list);
    if (list.length) sessionStorage.setItem(filesKey, JSON.stringify(list));
    else sessionStorage.removeItem(filesKey);
  };
  const adapter = useMemo(() => ({
    async *run({messages, abortSignal}) {
      const message = messages.at(-1);
      const question = message.content.filter(p => p.type === "text").map(p => p.text).join("\n");
      const files = draftRef.current;
      if (files.length) {
        setPosted(items=>({...items,[message.id]:files}));
        updateDraft([]);
      }
      const content = [];
      onRunning(true);
      try {
        const response = await fetch("/api/chat", {method:"POST", headers,
          body:JSON.stringify({thread, question, attachment_ids:files.map(file=>file.id)}), signal:abortSignal});
        if (!response.ok) throw new Error((await response.json()).error);
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let pending = "";
        let terminal = false;
        for (;;) {
          const {value, done} = await reader.read();
          if (done) break;
          pending += decoder.decode(value, {stream:true});
          let boundary;
          while ((boundary = pending.indexOf("\n\n")) !== -1) {
            const entry = pending.slice(0, boundary);
            pending = pending.slice(boundary + 2);
            if (!entry.startsWith("data: ")) continue;
            const event = JSON.parse(entry.slice(6));
            if (event.kind === "context") {
              onUsage(thread, event);
              continue;
            } else if (event.kind === "text") {
              const last = content.at(-1);
              if (last?.type === "text") content[content.length - 1] = {...last, text: last.text + event.text};
              else content.push({type:"text", text:event.text});
            } else if (event.kind === "tool") {
              content.push({type:"tool-call", toolCallId:event.id, toolName:event.name,
                args:event.args, argsText:JSON.stringify(event.args)});
            } else if (event.kind === "result") {
              const index = content.findLastIndex(p => p.toolCallId === event.id);
              if (index >= 0) content[index] = {...content[index], result:event.result, isError:event.error};
            } else if (event.kind === "error") {
              content.push({type:"text",text:"**Ошибка запроса.** " + event.message});
              yield {content:[...content], status:{type:"incomplete", reason:"error"}};
              onDone(thread);
              return;
            } else if (event.kind === "done" || event.kind === "paused" || event.kind === "stopped") {
              terminal = true;
              notifyDesktop(event);
              onDone(thread);
            }
            yield {content:[...content]};
          }
        }
        if (!terminal && !abortSignal.aborted) onReconnect(thread);
      } catch (error) {
        if (abortSignal.aborted) return;
        if (error instanceof TypeError) onReconnect(thread);
        else yield {content:[...content, {type:"text",text:"**Ошибка запроса.** " + error.message}]};
      } finally {
        onRunning(false);
      }
    },
  }), [thread, filesKey, onDone, onRunning, onReconnect, onUsage]);
  const runtime = useLocalRuntime(adapter, {initialMessages:initial});
  const composer = runtime.thread.composer;
  useEffect(() => {
    const text = sessionStorage.getItem(textKey);
    if (text) composer.setText(text);
    return composer.subscribe(() => {
      const {text} = composer.getState();
      if (text) sessionStorage.setItem(textKey, text);
      else sessionStorage.removeItem(textKey);
    });
  }, [composer, textKey]);
  const canAttach = () => Boolean(profile) && !locked && !modelOpen && !uploadingRef.current && !runtime.thread.getState().isRunning;
  async function attachFiles(files) {
    if (!files.length || !canAttach()) return;
    if (files.length + draftRef.current.length > 5) {
      setUploadError("Можно прикрепить до 5 файлов за сообщение.");
      return;
    }
    uploadingRef.current = true;
    setUploading(true);setUploadError("");
    try {
      for (const file of files) {
        if (file.size > 6 * 1024 * 1024) throw new Error("Размер файла превышает 6 МиБ.");
        const content = await new Promise((resolve,reject)=>{
          const reader = new FileReader();
          reader.onload=()=>resolve(reader.result.split(",")[1]);
          reader.onerror=()=>reject(new Error("Не удалось прочитать файл."));
          reader.readAsDataURL(file);
        });
        const added = await api("attach",{thread,name:file.name,content});
        updateDraft([...draftRef.current,added]);
      }
      if (!runtime.thread.composer.getState().text.trim()) {
        runtime.thread.composer.setText("Разбери прикреплённые файлы.");
      }
    } catch(e) {setUploadError(e.message);}
    finally {uploadingRef.current = false;setUploading(false);}
  }
  const showDropTarget = useEffectEvent(event => {
    const available = canAttach();
    event.dataTransfer.dropEffect = available ? "copy" : "none";
    setDragging(available);
  });
  const attachDroppedFiles = useEffectEvent(files => attachFiles(files));
  const pasteImages = useEffectEvent(event => {
    if (event.defaultPrevented || !canAttach()) return;
    const images = [];
    for (const file of event.clipboardData?.files || []) {
      const extension = screenshotExtensions.get(file.type);
      if (extension) images.push(new File([file], `Скриншот.${extension}`, {type:file.type}));
    }
    if (!images.length) return;
    event.preventDefault();
    attachFiles(images);
  });
  useEffect(() => {
    const conversation = conversationRef.current;
    const listeners = new AbortController();
    const options = {signal:listeners.signal};
    const allowDrop = event => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      showDropTarget(event);
    };
    conversation.addEventListener("dragenter", allowDrop, options);
    conversation.addEventListener("dragover", allowDrop, options);
    conversation.addEventListener("dragleave", event => {
      if (!conversation.contains(event.relatedTarget)) setDragging(false);
    }, options);
    conversation.addEventListener("drop", event => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      setDragging(false);
      attachDroppedFiles(Array.from(event.dataTransfer.files));
    }, options);
    document.addEventListener("paste", event => pasteImages(event), options);
    return () => listeners.abort();
  }, [conversationRef]);
  const stop = () => {
    api("stop").catch(() => {});
  };
  return <ChatContext.Provider value={{thread,posted}}><AssistantRuntimeProvider runtime={runtime}>
    <ThreadPrimitive.Root className="thread">
      {dragging && canAttach() && <div className="drop-hint" role="status">Отпустите файлы, чтобы прикрепить их к сообщению</div>}
      <ThreadPrimitive.Viewport className="viewport">
        <ThreadPrimitive.Empty><div className="welcome"><img className="mark" src={appIcon} alt="" />
          <h1>Чем помочь с 1С?</h1><p>Спросите о коде, метаданных или записях выбранной базы.</p>
        </div></ThreadPrimitive.Empty>
        <ThreadPrimitive.Messages components={{UserMessage, AssistantMessage}} />
      </ThreadPrimitive.Viewport>
      <ComposerPrimitive.Root className="composer">
        {!locked && draft.length > 0 && <ul className="file-chips" aria-label="Файлы в черновике">
          {draft.map(file=><li key={file.id}><Icon name="paperclip" />{file.name}<button type="button" aria-label={"Убрать "+file.name}
            onClick={()=>updateDraft(draftRef.current.filter(x=>x.id!==file.id))}><Icon name="x" /></button></li>)}
        </ul>}
        {uploadError && <p className="bad" role="alert">{uploadError}</p>}
        {!locked && <div className="composer-row">
          <input ref={fileInput} type="file" accept=".docx,.xlsx,.csv,.txt,.png,.jpg,.jpeg,.webp" multiple hidden
            onChange={event=>{
              const files = Array.from(event.target.files);
              event.target.value = "";
              attachFiles(files);
            }} />
          <ThreadPrimitive.If running={false}><button type="button" className="attach-button" disabled={!profile || uploading}
            title="Прикрепить файл" aria-label={uploading ? "Добавляю файлы" : "Прикрепить файл"}
            onClick={()=>fileInput.current.click()}><Icon name={uploading ? "clock" : "paperclip"} /></button></ThreadPrimitive.If>
          <IconField name="edit"><ComposerPrimitive.Input placeholder="Сообщение аналитику" rows={1}
            disabled={!profile || uploading || modelOpen}
            addAttachmentOnPaste={false} aria-label="Сообщение аналитику" /></IconField>
        </div>}
        <div className="composer-footer">
          <button type="button" className="composer-model" onClick={changeModel} disabled={modelLocked}
            title={profile?.model || "Выбрать модель"}>
            <Icon name="chip" /><span>{profile?.model || "Выбрать модель"}</span>
          </button>
          {profile && <ContextMeter usage={usage} profile={profile} />}
          {!locked && <div className="composer-actions">
            <ThreadPrimitive.If running><button type="button" onClick={stop} title="Стоп" aria-label="Стоп">
              <Icon name="stop" /><span>Стоп</span>
            </button></ThreadPrimitive.If>
            <ThreadPrimitive.If running={false}><ComposerPrimitive.Send disabled={!profile || uploading || modelOpen}
              title="Отправить" aria-label="Отправить">
              <Icon name="send" /><span>Отправить</span>
            </ComposerPrimitive.Send></ThreadPrimitive.If>
          </div>}
        </div>
      </ComposerPrimitive.Root>
    </ThreadPrimitive.Root>
  </AssistantRuntimeProvider></ChatContext.Provider>;
}

function ModelSettings({presets, profile, known, save, close, chatSettings, maxToolLimit, maxPromptLength,
                        defaultPrompt, onChatSettings}) {
  const [form, setForm] = useState(profile ? {...profile,key:""} : {...presets.custom, preset:"custom", key:""});
  const [tested, setTested] = useState(Boolean(profile));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [limit, setLimit] = useState(String(chatSettings.tool_limit));
  const [prompt, setPrompt] = useState(chatSettings.agent_prompt);
  const [chatFeedback, setChatFeedback] = useState(null);
  const hasSavedKey = known[form.preset]?.has_key && form.url.trim().replace(/\/$/,"") ===
    known[form.preset].url.replace(/\/$/,"");
  const manual = form.context_mode === "manual";
  const change = (key, value) => {
    setTested(false); setError("");
    const resetSource = ["url","model","key","context_mode"].includes(key);
    setForm(f => ({...f, context_source:resetSource ? undefined : f.context_source, [key]:value}));
  };
  const verify = async () => {
    setBusy(true); setError("");
    try {
      const result = await api("model/test", form);
      setForm(f => ({...f,...result.profile}));
      setTested(true);
    }
    catch (e) {setError(e.message);}
    finally {setBusy(false);}
  };
  const saveChat = async event => {
    event.preventDefault();
    setBusy(true);
    setChatFeedback(null);
    try {
      const result = await api("chat/settings", {tool_limit:Number(limit), agent_prompt:prompt});
      onChatSettings(result);
      setPrompt(result.agent_prompt);
      setChatFeedback({text:"Настройки чата сохранены.",error:false});
    } catch(e) {
      setChatFeedback({text:e.message,error:true});
    } finally {
      setBusy(false);
    }
  };
  return <div className="shade"><section className="panel" role="dialog" aria-modal="true" aria-labelledby="model-title">
    <h2 id="model-title">Настройки модели</h2>
    <fieldset disabled={busy}>
      <label>Провайдер<IconField name="layers"><select value={form.preset} onChange={e => {
        const preset = e.target.value;
        setTested(false); setError(""); setForm({...presets[preset], ...known[preset], preset, key:""});
      }}>{Object.entries(presets).map(([id,p]) => <option key={id} value={id}>{p.name}</option>)}</select></IconField></label>
      <label>Базовый URL<IconField name="link"><input value={form.url} onChange={e=>change("url",e.target.value)} /></IconField></label>
      <label>Имя модели<IconField name="chip"><input value={form.model} onChange={e=>change("model",e.target.value)} /></IconField></label>
      <label>Окно контекста<IconField name="layers"><select value={form.context_mode ?? "auto"}
        onChange={e=>change("context_mode",e.target.value)}>
        <option value="auto">Определять автоматически</option>
        <option value="manual">Задать вручную</option>
      </select></IconField></label>
      {manual ? <label>Окно контекста, токенов<IconField name="layers">
        <input type="number" min="256" max="2147483647" value={form.context_window}
          onChange={e=>change("context_window", Number(e.target.value))} />
      </IconField></label> : <p role="status">{form.context_source
        ? `${form.context_window.toLocaleString("ru-RU")} токенов. ${windowSources[form.context_source]}`
        : "Размер окна появится после проверки модели."}</p>}
      <label>Резерв на ответ, токенов<IconField name="gauge">
        <input type="number" min="1" max={form.context_window - 1} value={form.response_reserve}
          onChange={e=>change("response_reserve", Number(e.target.value))} />
      </IconField></label>
      <label>Подсчёт токенов<IconField name="gauge"><select value={form.tokenizer}
        onChange={e=>change("tokenizer", e.target.value)}>
        <option value="estimate">Оценка приложения</option>
        <option value="vllm">Токенизатор vLLM</option>
      </select></IconField></label>
      <label>API-ключ<IconField name="key"><input type="password" value={form.key} placeholder={hasSavedKey?"Используется сохранённый ключ":""}
        onChange={e=>change("key",e.target.value)} /></IconField></label>
    </fieldset>
    {error && <p role="alert" className="bad">{error}</p>}
    {tested && <p role="status" className="good">Модель вызвала инструмент и использовала результат.</p>}
    <div className="buttons"><button onClick={close} disabled={busy}><Icon name="x" />Закрыть</button>
      <button onClick={verify} disabled={busy || !form.url || !form.model}>
        <Icon name={busy ? "clock" : "check"} />{busy ? "Проверяю…" : "Проверить модель"}</button>
      <button className="primary" disabled={!tested || busy} onClick={async ()=>{
        setBusy(true);setError("");
        try {
          const result=await api("model/apply", form);
          save(result.profile, result.model_profiles);
        } catch(e) {setError(e.message);}
        finally {setBusy(false);}
      }}><Icon name="check" />Применить</button></div>
    <form className="chat-settings" onSubmit={saveChat}>
      <label>Лимит вызовов за ответ
        <IconField name="gauge"><input type="number" min="1" max={maxToolLimit} step="1" value={limit}
          onChange={e=>{setLimit(e.target.value);setChatFeedback(null);}} required disabled={busy} /></IconField>
      </label>
      <label className="agent-prompt">Личный промпт аналитика
        <IconField name="edit"><textarea rows={4} maxLength={maxPromptLength} value={prompt}
          placeholder={defaultPrompt} disabled={busy}
          onChange={e=>{setPrompt(e.target.value);setChatFeedback(null);}} /></IconField>
      </label>
      <button disabled={busy || (Number(limit)===chatSettings.tool_limit && prompt===chatSettings.agent_prompt)}>
        <Icon name="save" />Сохранить настройки чата
      </button>
      {chatFeedback && <p role={chatFeedback.error?"alert":"status"} className={chatFeedback.error?"bad":"good"}>
        {chatFeedback.text}
      </p>}
    </form>
  </section></div>;
}

function AppName({version, heading = false}) {
  const Label = heading ? "h1" : "span";
  return <div className="brand">
    <img className="mark small" src={appIcon} alt="" />
    <div><Label>Аналитик 1С</Label><span className="app-version">{version || "сборка разработки"}</span></div>
  </div>;
}

function Login({state, account, setAccount, onOpen, onQuit, onForget, saved, baseStartupMessage, updatePanel}) {
  const [form,setForm] = useState({git:state.git, gateway:"", username:"", password:"", otp:""});
  const [repo,setRepo] = useState("");
  const [connection,setConnection] = useState("");
  const [baseName,setBaseName] = useState("");
  const [baseUser,setBaseUser] = useState("");
  const [basePassword,setBasePassword] = useState("");
  const [useSaved,setUseSaved] = useState(true);
  const [busy,setBusy] = useState("");
  const [error,setError] = useState("");
  const identity = saved.identity;
  useEffect(()=>{
    if (identity) setForm(form=>({...form,git:identity.git,gateway:identity.gateway,username:identity.user}));
  },[identity?.git,identity?.gateway,identity?.user]);
  const update = (key, value) => setForm(f=>({...f,[key]:value}));
  async function action(kind) {
    setBusy(kind);setError("");
    try {
      if (kind === "connect") {
        onOpen(await api("connect",{repo,connection,base_name:baseName,one_c_user:baseUser,one_c_password:basePassword,
          use_saved_1c:Boolean(account?.saved_1c && useSaved)}));
      } else if (kind === "logout") {
        await api("logout"); setAccount(null); setRepo("");
      } else {
        const result = await api("login",{...form, method:kind});
        setAccount(result);
        setRepo(result.projects.includes(repo) ? repo : "");
      }
    } catch(e) {setError(e.message);}
    finally {update("password",""); update("otp","");setBasePassword("");setBusy("");}
  }
  return <main className="entry"><section className="panel">
    <div className="app-heading"><AppName version={state.app_version} heading />{updatePanel}</div>
    {account ? <div className="identity"><span>{account.user} · Gitea</span>
      <button disabled={Boolean(busy)} onClick={()=>action("logout")}><Icon name="logout" />Выйти</button></div> :
      <form onSubmit={e=>{e.preventDefault();action("password");}}>
        <fieldset disabled={Boolean(busy) || saved.status==="checking"}>
          <label>Адрес Gitea<IconField name="link"><input value={form.git} onChange={e=>update("git",e.target.value)} required /></IconField></label>
          {form.git.replace(/\/$/,"") !== state.git && <label>Адрес MCP-шлюза<IconField name="link">
            <input value={form.gateway} onChange={e=>update("gateway",e.target.value)} /></IconField></label>}
          <div className="two"><label>Логин<IconField name="user"><input autoComplete="username" value={form.username} onChange={e=>update("username",e.target.value)} required /></IconField></label>
            <label>Пароль<IconField name="lock"><input type="password" autoComplete="current-password" value={form.password} onChange={e=>update("password",e.target.value)} required /></IconField></label></div>
          <details className="otp"><summary><Icon name="key" />Код двухфакторной авторизации</summary>
            <IconField name="key"><input aria-label="Одноразовый код" autoComplete="one-time-code" value={form.otp} onChange={e=>update("otp",e.target.value)} /></IconField></details>
          <div className="buttons"><button type="button" onClick={()=>action("oauth")}><Icon name="browser" />Войти через браузер</button>
            <button className="primary"><Icon name="login" />Войти</button></div>
        </fieldset>
      </form>}
    <form onSubmit={e=>{e.preventDefault();action("connect");}}>
      <fieldset disabled={!account || Boolean(busy)}>
        <label>Проект Gitea<IconField name="branch"><select value={repo} onChange={e=>setRepo(e.target.value)} required>
          <option value="">Выберите проект</option>{account?.projects.map(p=><option key={p}>{p}</option>)}</select></IconField></label>
        <label>Путь к базе 1С<IconField name="database"><input placeholder={'File="D:\\Bases\\Demo"; или Srvr="srv";Ref="erp";'}
          value={connection} onChange={e=>{setConnection(e.target.value);setBaseName("");setBasePassword("");}} required /></IconField></label>
        {!!state.bases.length && <label>Базы из списка запуска<IconField name="database"><select value={baseName} onChange={e=>{
          setBaseName(e.target.value);
          setConnection(state.bases.find(b=>b.name===e.target.value)?.connection || "");
          setBaseUser("");
          setBasePassword("");
        }}><option value="">Подставить путь из списка</option>{state.bases.map(b=><option key={b.name}>{b.name}</option>)}</select></IconField></label>}
        <div className="two"><label>Логин 1С<IconField name="user"><input autoComplete="off" value={baseUser} onChange={e=>setBaseUser(e.target.value)} /></IconField></label>
          <label>Пароль 1С<IconField name="lock"><input type="password" autoComplete="off" value={basePassword} onChange={e=>setBasePassword(e.target.value)} /></IconField></label></div>
        {account?.saved_1c > 0 && <label className="remember-check"><input type="checkbox" checked={useSaved}
          onChange={e=>setUseSaved(e.target.checked)} /> <span><Icon name="key" />Использовать сохранённый вход 1С, если он есть для этой базы</span></label>}
        <p className="muted credential-hint">Чтобы войти через Windows, оставьте поля 1С пустыми и снимите флажок сохранённого входа, если он показан.</p>
        <button className="primary open" disabled={!repo || !connection || (basePassword && !baseUser.trim())}><Icon name="chat" />Открыть чат</button>
      </fieldset>
    </form>
    {(baseStartupMessage || busy) && <p role="status" className="muted">
      {baseStartupMessage || (busy === "connect" ? "Проверяю индекс main…" : "Проверяю вход в Gitea…")}</p>}
    {(baseStartupMessage || (account && error)) && <button type="button" onClick={()=>
      api("base/show").catch(e=>setError(e.message))}><Icon name="external" />Открыть 1С</button>}
    {account?.projects.length === 0 && <p>Нет доступных репозиториев.</p>}
    {saved.status==="checking" && <p role="status">Восстанавливаю сохранённый вход в Gitea…</p>}
    {saved.status==="expired" && <p role="status">Требуется повторный вход в Gitea.</p>}
    {saved.status==="offline" && <p role="status">Gitea недоступна. <button type="button" onClick={saved.retry}>
      <Icon name="refresh" />Повторить вход</button></p>}
    {error && <p role="alert" className="bad">{error}</p>}
    <div className="login-actions">
      <button type="button" onClick={onQuit}><Icon name="power" />Завершить работу</button>
      {saved.remembered && <button type="button" disabled={Boolean(busy) || saved.status==="checking"} onClick={onForget}>
        <Icon name="key" />Забыть учётные данные</button>}
    </div>
  </section></main>;
}

function App() {
  const [state,setState] = useState(null), [account,setAccount] = useState(null), [context,setContext] = useState(null);
  const [profile,setProfile] = useState(null), [modelOpen,setModelOpen] = useState(false), [running,setRunning] = useState(false);
  const [modelProfiles,setModelProfiles] = useState({});
  const [chatSettings,setChatSettings] = useState(null);
  const [contextUsage,setContextUsage] = useState(null);
  const [threadLoading,setThreadLoading] = useState(false);
  const [threads,setThreads] = useState([]), [thread,setThread] = useState(crypto.randomUUID()), [initial,setInitial] = useState([]);
  const [error,setError] = useState("");
  const [phase,setPhase] = useState("done"), [reason,setReason] = useState("");
  const [writes,setWrites] = useState([]), [writeBusy,setWriteBusy] = useState(null);
  const [revision,setRevision] = useState(0), [resumeBusy,setResumeBusy] = useState(false);
  const [offline,setOffline] = useState(false), [baseStatus,setBaseStatus] = useState("idle");
  const [baseStartSlow,setBaseStartSlow] = useState(false);
  const [exportOpen,setExportOpen] = useState(false), [exportBusy,setExportBusy] = useState(false);
  const [closed,setClosed] = useState(false);
  const [remembered,setRemembered] = useState(false), [signInStatus,setSignInStatus] = useState("idle");
  const [savedIdentity,setSavedIdentity] = useState(null);
  const selected = useRef(thread), boot = useRef(null), connectionLost = useRef(false);
  const threadRequest = useRef(0), pendingThread = useRef(null);
  const automatic = useRef(false);
  const scopeKey = useRef("");
  const conversationRef = useRef(null);
  const desktopUpdate = useDesktopUpdate(Boolean(state) && !closed);
  const choose = React.useCallback(id=>{
    threadRequest.current++;
    pendingThread.current = null;
    setThreadLoading(false);
    if (selected.current !== id) setContextUsage(null);
    selected.current=id;setThread(id);
    if (scopeKey.current) sessionStorage.setItem(scopeKey.current,id);
  },[]);
  const load = React.useCallback(async (id, {rebuild = true, select = false} = {})=>{
    if (!select && (selected.current !== id || pendingThread.current)) return;
    if (select) {
      pendingThread.current = id;
      setThreadLoading(true);
      setExportOpen(false);
    }
    const request = ++threadRequest.current;
    try {
      const detail = await api("thread",{thread:id});
      if (request !== threadRequest.current) return;
      if (select) choose(id);
      setPhase(detail.phase);setReason(detail.reason||"");setWrites(detail.writes || []);
      setContextUsage(detail.context_usage);
      if (rebuild) {setInitial(detail.messages);setRevision(n=>n+1);}
    } catch (error) {
      if (request !== threadRequest.current) return;
      if (select) {
        pendingThread.current = null;
        setThreadLoading(false);
      }
      throw error;
    }
  },[choose]);
  const refresh = React.useCallback(()=>api("threads").then(setThreads).catch(e=>setError(e.message)),[]);
  const updateUsage = React.useCallback((id, usage)=>{
    if (selected.current === id) setContextUsage(previous => ({
      ...usage,
      compression: usage.compression ?? (previous?.profile === usage.profile ? previous.compression : undefined),
    }));
  },[]);
  const terminal = React.useCallback(id=>{
    refresh();
    load(id,{rebuild:false}).catch(()=>{connectionLost.current=true;setOffline(true);});
  },[load,refresh]);
  const reconnect = React.useCallback(()=>{
    connectionLost.current=true;
    setOffline(true);
  },[]);
  const openContext = React.useCallback((next, user, restore=false)=>{
    scopeKey.current=JSON.stringify([location.origin,user,next.repo,next.base,next.branch]);
    const id=(restore && sessionStorage.getItem(scopeKey.current)) || crypto.randomUUID();
    setInitial([]);setPhase("done");setReason("");setWrites([]);setContext(next);choose(id);
    refresh();
    if (restore) load(id,{select:true}).catch(e=>setError(e.message));
  },[choose,load,refresh]);
  useEffect(()=>{
    api("state").then(next=>{
      setState(next);setProfile(next.profile);setBaseStatus(next.base_status);setBaseStartSlow(next.base_start_slow);
      setModelProfiles(next.model_profiles || {});
      setChatSettings({tool_limit:next.tool_limit,agent_prompt:next.agent_prompt});
      setRemembered(next.remembered || Boolean(next.profile));setSignInStatus(next.sign_in_status || "idle");
      setSavedIdentity(next.saved_identity);
      automatic.current=next.sign_in_status==="checking";
      boot.current=next.boot;
      if(next.account)setAccount(next.account);
      if(next.context && next.account)openContext(next.context,next.account.user,true);
    }).catch(e=>setError(e.message));
  },[openContext]);
  useEffect(()=>{
    if (!state || closed)return;
    let active=true;
    let polling=false;
    const timer=setInterval(async ()=>{
      if (polling)return;
      polling=true;
      try {
        const status=await api("session");
        if(!active)return;
        setBaseStatus(status.base_status);setBaseStartSlow(status.base_start_slow);
        setRemembered(status.remembered || Boolean(profile));
        setSignInStatus(status.sign_in_status || "idle");
        setSavedIdentity(status.saved_identity);
        if (status.account) setAccount(current => current?.user===status.account.user &&
          current?.saved_1c===status.account.saved_1c && current?.projects.join("\n")===status.account.projects.join("\n")
          ? current : status.account);
        if (automatic.current && status.sign_in_status!=="checking") {
          automatic.current=false;
          if (!context && status.context && status.account) openContext(status.context,status.account.user,true);
        }
        if (boot.current!==status.boot || connectionLost.current) {
          if (context && !status.context) {
            setContext(null);setAccount(status.account);choose(selected.current);
            setError("Сеанс подключения истёк. Войдите, чтобы открыть сохранённый диалог.");
          } else if (context) {
            await load(selected.current);
            await refresh();
          }
          boot.current=status.boot;
          connectionLost.current=false;setOffline(false);
        } else if (context && phase==="running" && !running && !resumeBusy) {
          await load(selected.current);
        }
      } catch {
        if(active && context)reconnect();
      } finally {polling=false;}
    },1300);
    return ()=>{active=false;clearInterval(timer);};
  },[state,context,load,refresh,reconnect,closed,phase,running,resumeBusy,openContext,profile,choose]);
  const reset = () => {setInitial([]);setPhase("done");setReason("");setWrites([]);setExportOpen(false);choose(crypto.randomUUID());};
  async function decideWrite(id, action) {
    const current = selected.current;
    setWriteBusy({id, action});setError("");
    try {
      await api("write/decision", {thread:current, id, decision:action});
      await load(current,{rebuild:false});
    } catch (e) {
      if (e instanceof TypeError) reconnect();
      else setError(e.message);
    } finally {
      setWriteBusy(null);
    }
  }
  async function resume() {
    setResumeBusy(true);setError("");
    const current = selected.current;
    try {
      const response=await fetch("/api/chat",{method:"POST",headers,body:JSON.stringify({thread:current,resume:true})});
      if(!response.ok)throw new Error((await response.json()).error);
      const reader=response.body.getReader();
      const decoder=new TextDecoder();
      let pending="";
      for (;;) {
        const {done,value}=await reader.read();
        if(done)break;
        pending+=decoder.decode(value,{stream:true});
        let boundary;
        while ((boundary=pending.indexOf("\n\n"))!==-1) {
          const entry=pending.slice(0,boundary);
          pending=pending.slice(boundary+2);
          if (entry.startsWith("data: ")) {
            const event=JSON.parse(entry.slice(6));
            if (event.kind==="context") updateUsage(current,event);
            else notifyDesktop(event);
          }
        }
      }
      await load(current);
      await refresh();
    } catch(e) {
      if(e instanceof TypeError)reconnect();
      else setError(e.message);
    } finally {setResumeBusy(false);}
  }
  async function save(format) {
    setExportBusy(true);setError("");
    try {
      const response=await fetch("/api/thread/export",{method:"POST",headers,body:JSON.stringify({thread,format})});
      if(!response.ok)throw new Error((await response.json()).error);
      const url=URL.createObjectURL(await response.blob());
      const encoded=response.headers.get("Content-Disposition")?.split("filename*=UTF-8''")[1];
      const link=document.createElement("a");
      link.href=url;link.download=encoded ? decodeURIComponent(encoded) : "Диалог."+format;
      link.click();setTimeout(()=>URL.revokeObjectURL(url),10000);
      setExportOpen(false);
    } catch(e) {setError(e.message);}
    finally {setExportBusy(false);}
  }
  async function quit() {
    try {await api("quit");setClosed(true);}
    catch(e){setError(e.message);}
  }
  async function forget() {
    try {
      await api("credentials/forget");
      automatic.current=false;
      setContext(null);setAccount(null);setProfile(null);setRemembered(false);setSavedIdentity(null);
      setSignInStatus("idle");setThreads([]);setError("");setModelProfiles({});reset();
    } catch(e){setError(e.message);}
  }
  async function retrySignIn() {
    try {automatic.current=true;await api("session/restore");setSignInStatus("checking");}
    catch(e){setError(e.message);}
  }
  const busy = running || resumeBusy || Boolean(writeBusy);
  const executingWrite = writes.some(item => item.status === "applying");
  const operationActive = busy || phase === "running" || executingWrite;
  const updatePanel = <DesktopUpdate {...desktopUpdate} busy={operationActive} />;
  const paused = ["paused","interrupted","stopped"].includes(phase);
  const awaitingWrite = writes.some(item => item.status === "pending" || item.status === "applying");
  const baseStarting = baseStatus === "connecting" || baseStatus === "recovering";
  const baseStartupMessage = baseStarting && (baseStartSlow
    ? "1С всё ещё запускается. Откройте окно 1С, если нужно подтвердить вход или открытие Toolkit."
    : "1С запускается…");
  if (closed) return <main className="entry" role="status">Приложение завершило работу. Можно закрыть вкладку.</main>;
  if (!state) return <main className="entry" role="status">{error || "Загружаю рабочее место…"}</main>;
  return <>
    {!context ? <Login state={state} account={account} setAccount={setAccount} onQuit={quit} onForget={forget}
      baseStartupMessage={baseStartupMessage} updatePanel={updatePanel}
      saved={{remembered,identity:savedIdentity,status:signInStatus,retry:retrySignIn}} onOpen={next=>{
      setError("");openContext(next,account?.user);if (!profile) setModelOpen(true);
    }} /> : <div className="workspace">
      <aside><div className="app-heading"><AppName version={state.app_version} />{updatePanel}</div>
        <button className="new" disabled={busy || offline} onClick={reset}><Icon name="plus" />Новый чат</button>
        <nav aria-label="История чатов">{threads.map(x=><button key={x.id} disabled={busy || offline}
          aria-current={x.id === thread ? "page" : undefined}
          onClick={()=>load(x.id,{select:true}).catch(e=>setError(e.message))}><Icon name="chat" />{x.title}</button>)}</nav>
        <button className="change" disabled={busy || offline} onClick={async()=>{
          try {await api("disconnect");setContext(null);setThreads([]);reset();}
          catch(e){setError(e.message);}
        }}><Icon name="swap" />Сменить проект или базу</button>
        {remembered && <button className="change" disabled={busy || offline} onClick={forget}><Icon name="key" />Забыть учётные данные</button>}
        <button className="change" disabled={busy || offline} onClick={quit}><Icon name="power" />Завершить работу</button>
      </aside>
      <main className="conversation" ref={conversationRef}>
        <header><div><strong>{context.repo} <small>main</small></strong><span>{context.base}</span></div>
          <div className="header-actions">
            <button disabled={offline || threadLoading || exportBusy || (!busy && !threads.some(entry=>entry.id===thread))} aria-expanded={exportOpen}
              onClick={()=>setExportOpen(!exportOpen)}><Icon name={exportBusy ? "clock" : "download"} />{exportBusy?"Готовлю файл…":"Сохранить диалог"}</button>
            {exportOpen && <div className="export-menu"><button onClick={()=>save("md")}><Icon name="file" />Markdown</button>
              <button onClick={()=>save("pdf")}><Icon name="file" />PDF</button></div>}
          </div></header>
        {offline && <p className="chat-status" role="status">Восстанавливаю связь с сервером. Переписка сохранена.</p>}
        {threadLoading && <p className="chat-status" role="status">Открываю диалог…</p>}
        {baseStarting && <p className="chat-status" role="status">{baseStartupMessage}</p>}
        {(baseStarting || baseStatus==="attention") && <div className="chat-status">
          {baseStatus==="attention" && <span>Проверьте вход или открытие Toolkit в 1С.</span>}
          <button onClick={()=>api("base/show").catch(e=>setError(e.message))}><Icon name="external" />Открыть 1С</button></div>}
        {error && <p role="alert" className="page-error bad">{error}</p>}
        <Chat key={thread+":"+revision} thread={thread} initial={initial} onDone={terminal}
          onReconnect={reconnect} onRunning={setRunning} conversationRef={conversationRef} modelOpen={modelOpen}
          profile={profile} usage={contextUsage} onUsage={updateUsage}
          changeModel={()=>setModelOpen(true)} modelLocked={operationActive || offline}
          locked={threadLoading || offline || paused || resumeBusy || Boolean(writeBusy) || baseStarting || (phase==="running" && !running)} />
        <WriteProposals items={writes} onDecision={decideWrite} busy={writeBusy}
          disabled={busy || offline || threadLoading || phase === "running"} ready={baseStatus === "ready"} />
        {(paused || resumeBusy) && <div className="chat-status resume">
          <span>{resumeBusy ? "Продолжаю с сохранённого шага…" : reason}</span>
          {resumeBusy ? <button onClick={()=>api("stop").catch(e=>setError(e.message))}><Icon name="stop" />Стоп</button> :
            !awaitingWrite && <button className="primary" disabled={offline || threadLoading || !profile || busy || baseStarting} onClick={resume}>
              <Icon name="arrow-right" />Продолжить</button>}
        </div>}
      </main></div>}
    {modelOpen && <ModelSettings presets={state.presets} profile={profile} known={modelProfiles}
      chatSettings={chatSettings} maxToolLimit={state.max_tool_limit} maxPromptLength={state.max_prompt_length}
      defaultPrompt={state.default_agent_prompt} onChatSettings={setChatSettings}
      save={(next,known)=>{
        setProfile(next);setModelProfiles(known||{});setModelOpen(false);setContextUsage(null);
        const target = pendingThread.current;
        if (context) (target ? load(target,{select:true}) : load(selected.current,{rebuild:false}))
          .catch(e=>setError(e.message));
      }} close={()=>setModelOpen(false)} />}
  </>;
}

createRoot(document.getElementById("root")).render(<App />);
