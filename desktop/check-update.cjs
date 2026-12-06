// Run only against local packages built with desktop/package.ps1 -UpdateTest.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const net = require("node:net");
const path = require("node:path");
const {spawn, spawnSync} = require("node:child_process");

const [mode, output, python = "python"] = process.argv.slice(2);
const scenarios = ["cold", "background", "offline-ready", "no-update", "offline", "archive",
  "signature", "disconnect", "rollback", "rollback-recovery"];
assert.ok(output && scenarios.includes(mode), "Usage: node desktop/check-update.cjs <scenario> <package-root> [python]");
const repo = path.resolve(__dirname, "..");
const root = path.resolve(output);
const app = path.join(root, "old", "AnalitikWorkspace");
const executable = path.join(app, "AnalitikWorkspace.exe");
assert.ok(fs.existsSync(executable), "Use a test package root containing old/AnalitikWorkspace/AnalitikWorkspace.exe");
const profile = fs.mkdtempSync(path.join(root, "p-"));
const data = path.join(profile, "AnalitikWorkspace");
const releases = path.join(data, "DesktopReleases");
const children = [];
const sockets = new Set();
let provider;
let feed;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
const read = file => fs.existsSync(file) ? fs.readFileSync(file, "utf8").trim() : null;
const active = () => read(path.join(releases, "active.txt"));
const control = path.join(releases, "prepared", "tag.txt");
const failure = path.join(releases, "prepared", "failed");
const title = version => "Аналитик 1С " + version;
const oldVersion = read(path.join(app, "version.txt"));

async function wait(probe, label, timeout = 35000) {
  const deadline = Date.now() + timeout;
  let error;
  do {
    try {
      const result = await probe();
      if (result) return result;
    } catch (caught) {
      error = caught;
    }
    await sleep(120);
  } while (Date.now() < deadline);
  throw Error(label + (error ? " — " + error.message : ""));
}

async function listen(server) {
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  return server.address().port;
}

async function port() {
  const server = net.createServer();
  const selected = await listen(server);
  await new Promise(resolve => server.close(resolve));
  return selected;
}

function launch(args = []) {
  const child = spawn(executable, args, {cwd: app, env: desktopEnv, stdio: "ignore"});
  children.push(child);
  return child;
}

async function stopFeed() {
  if (!feed) return;
  const child = feed;
  feed = null;
  child.kill();
  await wait(() => child.exitCode !== null || child.signalCode !== null, "Update fixture did not stop", 5000);
}

async function serve(packageName, fault) {
  await stopFeed();
  const packagePath = path.join(root, packageName);
  const tag = read(path.join(packagePath, "AnalitikWorkspace", "release-tag.txt"));
  assert.ok(tag, "Missing package " + packageName);
  const args = [path.join(__dirname, "update-fixture.py"), packagePath, tag,
    "--port", String(feedPort), "--chunk-delay", "0.04"];
  if (fault) args.push("--fault", fault);
  feed = spawn(python, args, {cwd: repo, windowsHide: true, stdio: ["ignore", "pipe", "pipe"]});
  children.push(feed);
  let startup = "";
  let requests = "";
  feed.stdout.on("data", chunk => {startup += chunk;});
  feed.stderr.on("data", chunk => {requests += chunk;});
  await wait(() => startup.trim() === feedUrl, "Update fixture did not start", 6000);
  return {tag, version: tag.replace(/^v/, ""), requests: () => requests};
}

const windowProbe = [
  "import ctypes as c, sys",
  "from ctypes import wintypes as w",
  "pid, title, action = int(sys.argv[1]), sys.argv[2], sys.argv[3]",
  "user = c.windll.user32",
  "user.IsWindowVisible.argtypes = (w.HWND,)",
  "user.PostMessageW.argtypes = (w.HWND, w.UINT, w.WPARAM, w.LPARAM)",
  "matches = []",
  "@c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)",
  "def inspect(hwnd, _):",
  "    owner = w.DWORD()",
  "    user.GetWindowThreadProcessId(hwnd, c.byref(owner))",
  "    if owner.value == pid and user.IsWindowVisible(hwnd):",
  "        text = c.create_unicode_buffer(200)",
  "        user.GetWindowTextW(hwnd, text, 200)",
  "        if text.value == title: matches.append(hwnd)",
  "    return True",
  "user.EnumWindows(inspect, 0)",
  "if matches and action == 'hide': user.PostMessageW(matches[0], 0x0112, 0xf060, 0)",
  "print(len(matches))",
].join("\n");

function visible(process, action = "inspect") {
  const result = spawnSync(python, ["-c", windowProbe, String(process.pid), title(oldVersion), action],
    {cwd: repo, encoding: "utf8", windowsHide: true, timeout: 4000});
  assert.equal(result.status, 0, result.stderr);
  return Number(result.stdout.trim()) > 0;
}

const endpoint = () => read(path.join(data, "local-url"));

async function post(name, body = {}) {
  const address = endpoint();
  assert.ok(address, "Workspace has no local endpoint");
  const html = await (await fetch(address, {signal: AbortSignal.timeout(3500)})).text();
  const token = html.match(/<meta name="workspace" content="([^"]+)">/)?.[1];
  assert.ok(token, "Workspace session metadata absent");
  return fetch(address + "/api/" + name, {method: "POST", signal: AbortSignal.timeout(6000),
    headers: {"X-Workspace": token, "Content-Type": "application/json"}, body: JSON.stringify(body)});
}

async function browser(version) {
  return wait(async () => {
    const address = endpoint();
    if (!address) return;
    const response = await fetch("http://127.0.0.1:" + debugPort + "/json/list", {signal: AbortSignal.timeout(1500)});
    const target = (await response.json()).find(page => page.type === "page" && page.url.startsWith(address));
    if (!target) return;
    const socket = new WebSocket(target.webSocketDebuggerUrl);
    sockets.add(socket);
    socket.addEventListener("close", () => sockets.delete(socket), {once: true});
    let attached = false;
    try {
      await new Promise((resolve, reject) => {
        const timer = setTimeout(() => reject(Error("WebView2 debugger connection timed out")), 2500);
        socket.addEventListener("open", () => {clearTimeout(timer); resolve();}, {once: true});
        socket.addEventListener("error", error => {clearTimeout(timer); reject(error);}, {once: true});
      });
      let id = 0;
      async function send(method, params) {
        const current = ++id;
        return new Promise((resolve, reject) => {
          const timer = setTimeout(() => {
            socket.removeEventListener("message", receive);
            reject(Error("WebView2 command timed out: " + method));
          }, 3000);
          function receive({data}) {
            const message = JSON.parse(data);
            if (current !== message.id) return;
            clearTimeout(timer);
            socket.removeEventListener("message", receive);
            if (message.error || message.result?.exceptionDetails) reject(Error(JSON.stringify(message)));
            else resolve(message.result);
          }
          socket.addEventListener("message", receive);
          socket.send(JSON.stringify({id: current, method, params}));
        });
      }
      const evaluate = async expression => (await send("Runtime.evaluate",
        {expression, returnByValue: true, awaitPromise: true})).result.value;
      if (await evaluate("document.querySelector('.app-version')?.textContent") === version) {
        attached = true;
        return {evaluate, send, close: () => socket.close()};
      }
    } finally {
      if (!attached) socket.close();
    }
  }, "Packaged WebView2 did not show version " + version, 65000);
}

const button = label => `[...document.querySelectorAll('button')].find(b=>b.textContent.trim()===${JSON.stringify(label)})`;
const click = (view, label) => view.evaluate(button(label) + "?.click()");
const status = view => view.evaluate("document.querySelector('.update-status')?.textContent");
const restart = "Перезапустить для обновления";
const restartVisible = `${button(restart)}?.getClientRects().length > 0`;
const ready = view => wait(() => view.evaluate(restartVisible), "Restart action was not visible when the package was ready", 55000);

async function quit(view) {
  view.close();
  assert.equal((await post("quit")).status, 200);
  await wait(() => !endpoint(), "Packaged backend did not stop");
}

async function modelFixture() {
  const account = "fixture";
  const repoName = "fixture/project";
  let finish;
  let started = false;
  provider = http.createServer(async (req, res) => {
    const url = new URL(req.url, origin);
    const reply = value => {
      res.setHeader("Content-Type", "application/json");
      res.end(JSON.stringify(value));
    };
    if (url.pathname === "/api/v1/user") return reply({login: account});
    if (url.pathname === "/api/v1/user/repos") return reply(url.searchParams.get("page") === "1" ? [{full_name: repoName}] : []);
    if (url.pathname === "/mcp") {
      let raw = "";
      for await (const chunk of req) raw += chunk;
      const body = JSON.parse(raw);
      const result = {initialize: {protocolVersion: "2025-03-26"}, "notifications/initialized": {},
        "tools/list": {tools: []}}[body.method];
      return reply({jsonrpc: "2.0", id: body.id, result});
    }
    if (url.pathname === "/v1/chat/completions") {
      for await (const _chunk of req) {}
      started = true;
      await new Promise(resolve => {finish = resolve;});
      return reply({choices: [{message: {role: "assistant", content: "Ответ тестовой модели."}, finish_reason: "stop"}]});
    }
    res.writeHead(404).end();
  });
  const origin = "http://127.0.0.1:" + await listen(provider);
  const seed = [
    "import json, sys",
    "from pathlib import Path",
    "from server.session import ActiveSession",
    "data, origin, user, repo = sys.argv[1:]",
    "data = Path(data)",
    "data.mkdir(parents=True, exist_ok=True)",
    "context = dict(repo=repo, base='Test', index=origin + '/mcp', project='fixture')",
    "login = dict(method='password', access='fixture', tokens_url=origin + '/tokens', token_id=1)",
    "session = dict(login=login, user=user, git=origin, gateway=origin, repos=[repo], scope='fixture', context=context, base=None, bases={})",
    "ActiveSession(data / 'credentials.dpapi').write(session)",
    "ActiveSession(data / 'model.dpapi').write(dict(preset='custom', url=origin + '/v1', model='fixture', context_mode='manual', context_window=65536, response_reserve=2048))",
  ].join("\n");
  const result = spawnSync(python, ["-c", seed, data, origin, account, repoName],
    {cwd: repo, encoding: "utf8", windowsHide: true, timeout: 10000});
  assert.equal(result.status, 0, result.stderr);
  return {started: () => started, finish: () => finish?.()};
}

async function background() {
  const model = await modelFixture();
  await serve("old");
  const first = launch();
  let view = await browser(oldVersion);
  try {
    const composer = "textarea[placeholder='Сообщение аналитику']";
    await wait(() => view.evaluate(`Boolean(document.querySelector(${JSON.stringify(composer)}))`), "Fixture chat did not open");
    await view.evaluate(`document.querySelector(${JSON.stringify(composer)}).focus()`);
    await view.send("Input.insertText", {text: "Проверка обновления"});
    await click(view, "Отправить");
    await wait(model.started, "The model did not receive the question");
    assert.ok(visible(first, "hide"), "Initial desktop window was not visible");
    await wait(() => !visible(first), "Close did not hide the app to tray");
    const release = await serve("next");
    await wait(() => release.requests().includes("AnalitikWorkspace-win-x64.zip"), "Background poll did not start a download", 18000);
    const duplicate = launch();
    await wait(() => duplicate.exitCode === 0 && visible(first), "Second instance did not restore the old window");
    const progress = new Set();
    await wait(async () => {
      const label = await status(view);
      if (label?.includes("Скачивание")) progress.add(label);
      return progress.size >= 2;
    }, "WebView2 did not show changing download progress");
    await ready(view);
    assert.equal(active(), null, "The foreground build switched without an explicit restart");
    assert.equal(await view.evaluate(button(restart) + "?.disabled"), true, "Restart button enabled during a model response");
    await view.evaluate("window.chrome.webview.postMessage('desktop-update:restart')");
    await wait(async () => (await view.evaluate("document.querySelector('.update-details')?.textContent"))?.includes("Дождитесь завершения"),
      "Backend rejection of restart during a model response was not shown");
    assert.equal(active(), null);
    model.finish();
    await wait(() => view.evaluate("document.body.innerText.includes('Ответ тестовой модели.')"), "Chat did not finish during background update");
    await wait(() => view.evaluate(button(restart) + "?.disabled === false"), "Restart stayed disabled after the response");
    await view.evaluate(`for (let i=0;i<2;i++) window.chrome.webview.postMessage('desktop-update:restart')`);
    view.close();
    await wait(() => active() === release.version, "Explicit restart did not activate the signed release", 90000);
    view = await browser(release.version);
    assert.equal((await (await post("state")).json()).profile.model, "fixture");
    assert.equal((release.requests().match(/"GET [^"]+AnalitikWorkspace-win-x64\.zip /g) || []).length, 1);
    await quit(view);
  } finally {
    model.finish();
    view.close();
  }
}

async function cold() {
  const release = await serve("next");
  const first = launch();
  await wait(() => release.requests().includes("AnalitikWorkspace-win-x64.zip"), "Cold start did not start downloading");
  assert.equal(visible(first), false, "Old window became visible during cold update");
  await wait(() => active() === release.version, "Cold launch did not activate the signed release", 90000);
  await quit(await browser(release.version));
}

async function offlineReady() {
  const release = await serve("next");
  const original = launch(["--skip-update"]);
  const view = await browser(oldVersion);
  await ready(view);
  assert.equal(read(control), release.tag);
  await quit(view);
  await wait(() => original.exitCode === 0, "Previous window did not close");
  await stopFeed();
  launch();
  await wait(() => active() === release.version, "Cold launch did not use its prepared package offline", 90000);
  await quit(await browser(release.version));
}

async function rollback(recover) {
  const broken = await serve("broken");
  launch();
  await wait(() => fs.existsSync(failure), "Candidate did not roll back to the old version", 100000);
  assert.equal(active(), null);
  let view = await browser(oldVersion);
  await wait(async () => (await status(view))?.includes("Не удалось"), "Rollback error was not shown");
  const stamp = fs.statSync(failure).mtimeMs;
  await sleep(4500);
  assert.equal(fs.statSync(failure).mtimeMs, stamp, "Unsuccessful version was tried again");
  assert.equal((broken.requests().match(/"GET [^"]+AnalitikWorkspace-win-x64\.zip /g) || []).length, 1);
  if (recover) {
    const fixed = await serve("fixed");
    await ready(view);
    assert.equal(read(control), fixed.tag);
    await click(view, restart);
    view.close();
    await wait(() => active() === fixed.version, "Corrected release did not activate", 90000);
    view = await browser(fixed.version);
  }
  await quit(view);
}

async function oldFallback() {
  if (mode === "no-update") await serve("old");
  else if (mode !== "offline") await serve("next", mode);
  launch();
  const view = await browser(oldVersion);
  assert.equal(active(), null);
  if (mode !== "no-update") {
    await wait(async () => (await status(view))?.includes("Не удалось"), "Update failure was not shown");
    assert.equal(fs.existsSync(control), false, "An unverified release was kept ready");
  }
  await quit(view);
}

let feedPort, debugPort, feedUrl, desktopEnv;
(async () => {
  feedPort = await port();
  debugPort = await port();
  feedUrl = "http://127.0.0.1:" + feedPort + "/releases/latest";
  desktopEnv = {...process.env, LOCALAPPDATA: profile, APPDATA: path.join(profile, "roaming"),
    WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS: "--remote-debugging-port=" + debugPort,
    ANALITIK_UPDATE_TEST_FEED: feedUrl, ANALITIK_UPDATE_TEST_INTERVAL_MS: "1500"};
  if (mode === "background") await background();
  else if (mode === "cold") await cold();
  else if (mode === "offline-ready") await offlineReady();
  else if (mode.startsWith("rollback")) await rollback(mode === "rollback-recovery");
  else await oldFallback();
  console.log(mode + ": passed; isolated profile " + profile);
})().catch(error => {
  console.error(mode + ": failed; isolated profile " + profile, error);
  process.exitCode = 1;
}).finally(async () => {
  for (const socket of sockets) socket.close();
  if (endpoint()) await post("quit").catch(() => {});
  for (const child of children) {
    if (child.exitCode === null && child.signalCode === null && child.pid)
      spawnSync("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"], {windowsHide: true, stdio: "ignore", timeout: 5000});
  }
  if (provider) {
    provider.closeAllConnections();
    provider.close();
  }
  // WebView2 can retain the debugger connection briefly while its process exits.
  process.exit(process.exitCode || 0);
});
