import React, {useEffect, useMemo, useState} from "react";
import {createRoot} from "react-dom/client";
import {AssistantRuntimeProvider, ThreadPrimitive, MessagePrimitive, ComposerPrimitive,
  ActionBarPrimitive, useLocalRuntime} from "@assistant-ui/react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import "./style.css";

const token = document.querySelector('meta[name="workspace"]').content;
const headers = {"Content-Type": "application/json", "X-Workspace": token};
const toolLabels = {
  rlm_projects: "Список проектов в индексе", rlm_start: "Открытие индекса main", rlm_help: "Описание поиска",
  rlm_execute: "Поиск по коду и метаданным", rlm_end: "Закрытие сеанса индекса",
  get_metadata: "Чтение метаданных 1С", execute_query: "Чтение данных 1С",
};

async function api(path, data = {}) {
  const response = await fetch("/api/" + path, {method: "POST", headers, body: JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  return result;
}

const Text = ({text}) => <Markdown remarkPlugins={[remarkGfm]} skipHtml components={{
  a: ({children, href}) => /^https?:\/\//i.test(href || "")
    ? <a href={href} target="_blank" rel="noreferrer">{children}</a> : <span>{children}</span>,
}}>{text}</Markdown>;

function Tool({toolName, args, result, isError, status}) {
  const finished = result !== undefined;
  return <details className="tool">
    <summary><span className="tool-icon" aria-hidden="true">⚙</span>{toolLabels[toolName] || toolName}
      <span className={isError ? "bad" : "tool-status"}>{isError ? "Ошибка" : finished ? "Готово" :
        status?.type === "running" ? "Выполняется…" : "Остановлено"}</span>
    </summary>
    <div className="tool-body"><strong>{toolName}</strong><pre>{JSON.stringify(args, null, 2)}</pre>
      {finished && <pre>{JSON.stringify(result, null, 2)}</pre>}</div>
  </details>;
}

function UserMessage() {
  return <MessagePrimitive.Root className="message user"><MessagePrimitive.Parts components={{Text}} /></MessagePrimitive.Root>;
}

function AssistantMessage() {
  return <MessagePrimitive.Root className="message assistant">
    <MessagePrimitive.Parts components={{Text, tools: {Fallback: Tool}}} />
    <MessagePrimitive.Error><span className="bad">Ответ прерван. Подробности приведены в сообщении.</span></MessagePrimitive.Error>
    <ActionBarPrimitive.Root className="message-actions"><ActionBarPrimitive.Copy>Копировать</ActionBarPrimitive.Copy></ActionBarPrimitive.Root>
  </MessagePrimitive.Root>;
}

function Chat({thread, initial, onDone, onRunning}) {
  const adapter = useMemo(() => ({
    async *run({messages, abortSignal}) {
      const question = messages.at(-1).content.filter(p => p.type === "text").map(p => p.text).join("\n");
      const content = [];
      onRunning(true);
      try {
        const response = await fetch("/api/chat", {method:"POST", headers,
          body:JSON.stringify({thread, question}), signal:abortSignal});
        if (!response.ok) throw new Error((await response.json()).error);
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let pending = "";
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
            if (event.kind === "text") {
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
              return;
            } else if (event.kind === "done") {
              onDone();
            }
            yield {content:[...content]};
          }
        }
      } catch (error) {
        if (abortSignal.aborted) return;
        yield {content:[...content, {type:"text",text:"**Ошибка запроса.** " + error.message}]};
      } finally {
        onRunning(false);
      }
    },
  }), [thread, onDone, onRunning]);
  const runtime = useLocalRuntime(adapter, {initialMessages:initial});
  const stop = () => {
    api("stop").catch(() => {});
    runtime.thread.cancelRun();
  };
  return <AssistantRuntimeProvider runtime={runtime}>
    <ThreadPrimitive.Root className="thread">
      <ThreadPrimitive.Viewport className="viewport">
        <ThreadPrimitive.Empty><div className="welcome"><div className="mark">1С</div>
          <h1>Чем помочь с 1С?</h1><p>Спросите о коде, метаданных или записях выбранной базы.</p>
        </div></ThreadPrimitive.Empty>
        <ThreadPrimitive.Messages components={{UserMessage, AssistantMessage}} />
      </ThreadPrimitive.Viewport>
      <ComposerPrimitive.Root className="composer">
        <ComposerPrimitive.Input placeholder="Сообщение аналитику" rows={1} aria-label="Сообщение аналитику" />
        <ThreadPrimitive.If running><button type="button" onClick={stop}>Стоп</button></ThreadPrimitive.If>
        <ThreadPrimitive.If running={false}><ComposerPrimitive.Send>Отправить</ComposerPrimitive.Send></ThreadPrimitive.If>
      </ComposerPrimitive.Root>
    </ThreadPrimitive.Root>
  </AssistantRuntimeProvider>;
}

function ModelSettings({presets, profile, save, close}) {
  const [form, setForm] = useState(profile ? {...profile,key:""} : {...presets.custom, preset:"custom", key:""});
  const [tested, setTested] = useState(Boolean(profile));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const change = (key, value) => {setTested(false); setError(""); setForm(f => ({...f,[key]:value}));};
  const verify = async () => {
    setBusy(true); setError("");
    try {await api("model/test", form); setTested(true);}
    catch (e) {setError(e.message);}
    finally {setBusy(false);}
  };
  return <div className="shade"><section className="panel" role="dialog" aria-modal="true" aria-labelledby="model-title">
    <h2 id="model-title">Настройки модели</h2>
    <fieldset disabled={busy}>
      <label>Провайдер<select value={form.preset} onChange={e => {
        setTested(false); setError(""); setForm({...presets[e.target.value], preset:e.target.value, key:""});
      }}>{Object.entries(presets).map(([id,p]) => <option key={id} value={id}>{p.name}</option>)}</select></label>
      <label>Базовый URL<input value={form.url} onChange={e=>change("url",e.target.value)} /></label>
      <label>Имя модели<input value={form.model} onChange={e=>change("model",e.target.value)} /></label>
      <label>API-ключ<input type="password" value={form.key} onChange={e=>change("key",e.target.value)} /></label>
    </fieldset>
    {error && <p role="alert" className="bad">{error}</p>}
    {tested && <p role="status" className="good">Модель вызвала инструмент и использовала результат.</p>}
    <div className="buttons"><button onClick={close} disabled={busy}>Закрыть</button>
      <button onClick={verify} disabled={busy || !form.url || !form.model}>{busy ? "Проверяю…" : "Проверить модель"}</button>
      <button className="primary" disabled={!tested || busy} onClick={async ()=>{
        setBusy(true);setError("");
        try {
          await api("model/apply", form);
          const {key, ...selection} = form;
          save(selection);
        } catch(e) {setError(e.message);}
        finally {setBusy(false);}
      }}>Применить</button></div>
  </section></div>;
}

function Login({state, account, setAccount, onOpen}) {
  const [form,setForm] = useState({git:state.git, gateway:"", username:"", password:"", otp:""});
  const [repo,setRepo] = useState("");
  const [connection,setConnection] = useState("");
  const [baseName,setBaseName] = useState("");
  const [busy,setBusy] = useState("");
  const [error,setError] = useState("");
  const update = (key, value) => setForm(f=>({...f,[key]:value}));
  async function action(kind) {
    setBusy(kind);setError("");
    try {
      if (kind === "connect") {
        onOpen(await api("connect",{repo,connection,base_name:baseName}));
      } else if (kind === "logout") {
        await api("logout"); setAccount(null); setRepo("");
      } else {
        const result = await api("login",{...form, method:kind});
        setAccount(result);
        setRepo(result.projects.includes(repo) ? repo : "");
      }
    } catch(e) {setError(e.message);}
    finally {update("password",""); update("otp","");setBusy("");}
  }
  return <main className="entry"><section className="panel">
    <div className="mark">1С</div><h1>Рабочее место аналитика</h1>
    {account ? <div className="identity"><span>{account.user} · Gitea</span>
      <button disabled={Boolean(busy)} onClick={()=>action("logout")}>Выйти</button></div> :
      <form onSubmit={e=>{e.preventDefault();action("password");}}>
        <fieldset disabled={Boolean(busy)}>
          <label>Адрес Gitea<input value={form.git} onChange={e=>update("git",e.target.value)} required /></label>
          {form.git.replace(/\/$/,"") !== state.git && <label>Адрес MCP-шлюза<input value={form.gateway} onChange={e=>update("gateway",e.target.value)} /></label>}
          <div className="two"><label>Логин<input autoComplete="username" value={form.username} onChange={e=>update("username",e.target.value)} required /></label>
            <label>Пароль<input type="password" autoComplete="current-password" value={form.password} onChange={e=>update("password",e.target.value)} required /></label></div>
          <details className="otp"><summary>Код двухфакторной авторизации</summary>
            <input aria-label="Одноразовый код" autoComplete="one-time-code" value={form.otp} onChange={e=>update("otp",e.target.value)} /></details>
          <div className="buttons"><button type="button" onClick={()=>action("oauth")}>Войти через браузер</button><button className="primary">Войти</button></div>
        </fieldset>
      </form>}
    <form onSubmit={e=>{e.preventDefault();action("connect");}}>
      <fieldset disabled={!account || Boolean(busy)}>
        <label>Проект Gitea<select value={repo} onChange={e=>setRepo(e.target.value)} required>
          <option value="">Выберите проект</option>{account?.projects.map(p=><option key={p}>{p}</option>)}</select></label>
        <label>Путь к базе 1С<input placeholder={'File="D:\\Bases\\Demo"; или Srvr="srv";Ref="erp";'}
          value={connection} onChange={e=>{setConnection(e.target.value);setBaseName("");}} required /></label>
        {!!state.bases.length && <label>Базы из списка запуска<select value={baseName} onChange={e=>{
          setBaseName(e.target.value);
          setConnection(state.bases.find(b=>b.name===e.target.value)?.connection || "");
        }}><option value="">Подставить путь из списка</option>{state.bases.map(b=><option key={b.name}>{b.name}</option>)}</select></label>}
        <button className="primary open" disabled={!repo || !connection}>Открыть чат</button>
      </fieldset>
    </form>
    {busy && <p role="status" className="muted">{busy === "connect" ? "Проверяю индекс main и запускаю 1С. Если появится окно 1С, войдите в базу." : "Проверяю вход в Gitea…"}</p>}
    {account?.projects.length === 0 && <p>Нет доступных репозиториев.</p>}
    {error && <p role="alert" className="bad">{error}</p>}
  </section></main>;
}

function App() {
  const [state,setState] = useState(null), [account,setAccount] = useState(null), [context,setContext] = useState(null);
  const [profile,setProfile] = useState(null), [modelOpen,setModelOpen] = useState(false), [running,setRunning] = useState(false);
  const [threads,setThreads] = useState([]), [thread,setThread] = useState(crypto.randomUUID()), [initial,setInitial] = useState([]);
  const [error,setError] = useState("");
  useEffect(()=>{api("state").then(next=>{setState(next);setProfile(next.profile);}).catch(e=>setError(e.message));},[]);
  const refresh = React.useCallback(()=>api("threads").then(setThreads).catch(e=>setError(e.message)),[]);
  const reset = () => {setInitial([]);setThread(crypto.randomUUID());};
  if (!state) return <main className="entry" role="status">{error || "Загружаю рабочее место…"}</main>;
  return <>
    {!context ? <Login state={state} account={account} setAccount={setAccount} onOpen={next=>{
      setError("");setContext(next);reset();refresh();if (!profile) setModelOpen(true);
    }} /> : <div className="workspace">
      <aside><div className="brand"><span className="mark small">1С</span>Аналитик</div>
        <button className="new" disabled={running} onClick={reset}>＋ Новый чат</button>
        <nav aria-label="История чатов">{threads.map(x=><button key={x.id} disabled={running}
          aria-current={x.id === thread ? "page" : undefined} onClick={async ()=>{
            try {setInitial(await api("thread",{thread:x.id}));setThread(x.id);}
            catch(e){setError(e.message);}
          }}>{x.title}</button>)}</nav>
        <button className="change" disabled={running} onClick={async()=>{
          try {await api("disconnect");setContext(null);setThreads([]);reset();}
          catch(e){setError(e.message);}
        }}>Сменить проект или базу</button>
      </aside>
      <main className="conversation">
        <header><div><strong>{context.repo} <small>main</small></strong><span>{context.base}</span></div>
          <button disabled={running} onClick={()=>setModelOpen(true)}>{profile ? profile.model : "Выбрать модель"}</button></header>
        {error && <p role="alert" className="page-error bad">{error}</p>}
        {profile ? <Chat key={thread} thread={thread} initial={initial} onDone={refresh} onRunning={setRunning} /> :
          <div className="welcome"><h1>Выберите модель</h1><button className="primary" onClick={()=>setModelOpen(true)}>Настроить инференс</button></div>}
      </main></div>}
    {modelOpen && <ModelSettings presets={state.presets} profile={profile}
      save={next=>{setProfile(next);setModelOpen(false);}} close={()=>setModelOpen(false)} />}
  </>;
}

createRoot(document.getElementById("root")).render(<App />);
