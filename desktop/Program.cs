using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class Program
{
    internal static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    internal static readonly string Profile = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA") ??
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AnalitikWorkspace");
    internal static readonly string Version = ReadVersion();

    private static string ReadVersion()
    {
        try { return DesktopUpdate.ReadVersion(Root).ToString(); }
        catch (IOException) { return "сборка разработки"; }
        catch (FormatException) { return "сборка разработки"; }
        catch (ArgumentException) { return "сборка разработки"; }
        catch (OverflowException) { return "сборка разработки"; }
        catch (UnauthorizedAccessException) { return "сборка разработки"; }
    }

    private static string InstanceSuffix()
    {
#if UPDATE_TEST
        using (var sha = SHA256.Create())
            return ".Test." + Convert.ToBase64String(sha.ComputeHash(Encoding.UTF8.GetBytes(
                Path.GetFullPath(Profile).ToUpperInvariant()))).Replace('/', '_');
#else
        return "";
#endif
    }

    internal static int UpdateCheckInterval()
    {
#if UPDATE_TEST
        int interval;
        if (int.TryParse(Environment.GetEnvironmentVariable("ANALITIK_UPDATE_TEST_INTERVAL_MS"), out interval) &&
            interval >= 1000 && interval <= 300000) return interval;
#endif
        return 30 * 60 * 1000;
    }

    private static bool Acquire(Mutex mutex, int timeout = 0)
    {
        try { return mutex.WaitOne(timeout); }
        catch (AbandonedMutexException) { return true; }
    }

    [STAThread]
    private static void Main(string[] args)
    {
        string group = InstanceSuffix();
        using (var activate = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\AnalitikWorkspace.Activate" + group))
        using (var instance = new Mutex(false, @"Local\AnalitikWorkspace.Desktop" + group))
        using (var updateGate = new Mutex(false, @"Local\AnalitikWorkspace.Update" + group))
        {
            if (args.Length != 0 && args[0] == "--handoff")
            {
                if (!Acquire(updateGate, 35000)) return;
                bool fallback;
                try { fallback = DesktopUpdate.HandoffNeedsFallback(args); }
                finally { updateGate.ReleaseMutex(); }
                if (fallback) DesktopUpdate.OpenPrevious();
                return;
            }
            if (DesktopUpdate.Redirect(args)) return;
            bool candidate = DesktopUpdate.IsCandidate(args);
            bool ownsGate = !candidate && Acquire(updateGate);
            if (!candidate && !ownsGate) { activate.Set(); return; }
            bool ownsInstance = false;
            try
            {
                ownsInstance = Acquire(instance);
                if (!ownsInstance) { activate.Set(); return; }
                DesktopUpdate.Snapshot startupUpdate = null;
                if (args.Length == 0)
                {
                    startupUpdate = DesktopUpdate.Check(null, CancellationToken.None, false).GetAwaiter().GetResult();
                    if (startupUpdate.status == "ready")
                    {
                        // Keep ordinary launches out while the candidate takes over the desktop mutex.
                        instance.ReleaseMutex();
                        ownsInstance = false;
                        if (DesktopUpdate.Install(startupUpdate.Tag, Guid.NewGuid().ToString("N"))) return;
                        ownsInstance = Acquire(instance, 5000);
                        if (!ownsInstance) return;
                        startupUpdate = DesktopUpdate.LastFailure();
                    }
                }
                else if (args[0] == "--skip-update") startupUpdate = DesktopUpdate.LastFailure();
                if (ownsGate)
                {
                    updateGate.ReleaseMutex();
                    ownsGate = false;
                }
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                using (var app = new DesktopWindow(activate, args, startupUpdate)) Application.Run(app);
            }
            finally
            {
                if (ownsInstance) instance.ReleaseMutex();
                if (ownsGate) updateGate.ReleaseMutex();
            }
        }
    }
}

internal sealed class DesktopWindow : Form
{
    private readonly WebView2 browser = new WebView2 { Dock = DockStyle.Fill };
    private readonly Icon appIcon;
    private readonly Icon trayIcon;
    private readonly Bitmap openIcon;
    private readonly Bitmap quitIcon;
    private readonly NotifyIcon tray;
    private readonly RegisteredWaitHandle activation;
    private readonly HttpClient http = new HttpClient(new HttpClientHandler { UseProxy = false }) {
        Timeout = TimeSpan.FromSeconds(5)
    };
    private readonly CancellationTokenSource lifetime = new CancellationTokenSource();
    private readonly JavaScriptSerializer json = new JavaScriptSerializer();
    private readonly System.Windows.Forms.Timer updateTimer = new System.Windows.Forms.Timer { Interval = 250 };
    private readonly System.Windows.Forms.Timer checkTimer = new System.Windows.Forms.Timer { Interval = Program.UpdateCheckInterval() };
    private readonly Stopwatch noticeTime = new Stopwatch();
    private readonly string[] arguments;
    private DesktopUpdate.Snapshot update = new DesktopUpdate.Snapshot("none");
    private DesktopUpdate.Snapshot installedNotice;
    private DesktopUpdate.Snapshot restartStatus;
    private string candidateTag;
    private Process server;
    private Uri address;
    private bool navigationSucceeded;
    private bool updateListenerReady;
    private bool updateUiReady;
    private bool candidateReported;
    private bool updateRunning;
    private bool restarting;
    private bool closing;
    private bool resourcesDisposed;

    public DesktopWindow(EventWaitHandle activate, string[] args, DesktopUpdate.Snapshot startupUpdate)
    {
        arguments = args;
        if (startupUpdate != null) update = startupUpdate;
        Text = "Аналитик 1С " + Program.Version;
        Width = 1250;
        Height = 880;
        MinimumSize = new Size(680, 480);
        StartPosition = FormStartPosition.CenterScreen;
        using (var icon = typeof(DesktopWindow).Assembly.GetManifestResourceStream("AnalitikWorkspace.ico"))
            appIcon = new Icon(icon, SystemInformation.IconSize);
        trayIcon = new Icon(appIcon, SystemInformation.SmallIconSize);
        Icon = appIcon;
        Controls.Add(browser);
        var menu = new ContextMenuStrip();
        openIcon = MenuIcon(false);
        quitIcon = MenuIcon(true);
        menu.Items.Add("Открыть окно", openIcon, (sender, e) => OpenWindow());
        menu.Items.Add("Завершить работу", quitIcon, async (sender, e) => await Quit());
        tray = new NotifyIcon { Icon = trayIcon, Text = "Аналитик 1С", ContextMenuStrip = menu };
        tray.MouseClick += (sender, e) => { if (e.Button == MouseButtons.Left) OpenWindow(); };
        tray.BalloonTipClicked += (sender, e) => OpenWindow();
        var handle = Handle;
        activation = ThreadPool.RegisterWaitForSingleObject(activate,
            (sender, timedOut) => { if (!IsDisposed) BeginInvoke((Action)OpenWindow); }, null, -1, false);
        Shown += async (sender, e) => await Start();
        updateTimer.Tick += (sender, e) => OnUpdateTick();
        checkTimer.Tick += (sender, e) => CheckForUpdate(false);
        VisibleChanged += (sender, e) => TrackNoticeTime();
        Resize += (sender, e) => TrackNoticeTime();
        FormClosing += (sender, e) => {
            if (!closing && e.CloseReason == CloseReason.UserClosing) { e.Cancel = true; Hide(); }
        };
    }

    private static Bitmap MenuIcon(bool quit)
    {
        var image = new Bitmap(32, 32);
        using (var graphics = Graphics.FromImage(image))
        using (var pen = new Pen(SystemColors.MenuText, 1.5f))
        {
            graphics.SmoothingMode = System.Drawing.Drawing2D.SmoothingMode.AntiAlias;
            graphics.ScaleTransform(2, 2);
            pen.StartCap = pen.EndCap = System.Drawing.Drawing2D.LineCap.Round;
            pen.LineJoin = System.Drawing.Drawing2D.LineJoin.Round;
            if (quit)
            {
                graphics.DrawArc(pen, 2.5f, 2.5f, 11, 11, -50, 280);
                graphics.DrawLine(pen, 8, 1.5f, 8, 7);
            }
            else
            {
                graphics.DrawRectangle(pen, 2, 3, 12, 10);
                graphics.DrawLine(pen, 2, 6, 14, 6);
            }
        }
        return image;
    }

    private async Task Start()
    {
        string ready = Path.Combine(Path.GetTempPath(), "analitik-" + Guid.NewGuid().ToString("N"));
        Exception startupError = null;
        try
        {
            Directory.CreateDirectory(Program.Profile);
            var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(Program.Profile, "WebView2"));
            await browser.EnsureCoreWebView2Async(environment);
            string exe = Path.Combine(Program.Root, "server", "AnalitikWorkspaceServer.exe");
            var launch = new ProcessStartInfo(exe, "--no-browser --ready-file \"" + ready + "\"") {
                WorkingDirectory = Path.GetDirectoryName(exe), UseShellExecute = false, CreateNoWindow = true
            };
            launch.EnvironmentVariables["ANALITIK_APP_VERSION"] = Program.Version;
            server = Process.Start(launch);
            var deadline = DateTime.UtcNow.AddSeconds(40);
            while (!File.Exists(ready))
            {
                if (server.HasExited || DateTime.UtcNow >= deadline) throw new InvalidOperationException(
                    "Сервер не запустился. Если открыта предыдущая версия, завершите её работу и запустите приложение снова.");
                await Task.Delay(100);
            }
            address = new Uri(File.ReadAllText(ready).Trim());
            browser.CoreWebView2.WebMessageReceived += OnMessage;
            browser.CoreWebView2.NewWindowRequested += (sender, e) => { e.Handled = true; OpenExternal(e.Uri); };
            browser.CoreWebView2.NavigationStarting += (sender, e) => {
                if (!IsLocal(e.Uri)) { e.Cancel = true; OpenExternal(e.Uri); }
                else
                {
                    navigationSucceeded = false;
                    updateListenerReady = false;
                    updateUiReady = false;
                    TrackNoticeTime();
                }
            };
            browser.CoreWebView2.NavigationCompleted += (sender, e) => {
                navigationSucceeded = e.IsSuccess && e.HttpStatusCode == 200;
                if (navigationSucceeded) CheckCandidate();
                else if (DesktopUpdate.IsCandidate(arguments) && !candidateReported) BeginInvoke((Action)Exit);
            };
            browser.Source = address;
            tray.Visible = true;
            server.EnableRaisingEvents = true;
            server.Exited += (sender, e) => {
                if (!IsDisposed) BeginInvoke((Action)(() => { if (!restarting) Exit(); }));
            };
            if (server.HasExited) Exit();
            else if (!DesktopUpdate.IsCandidate(arguments)) checkTimer.Start();
        }
        catch (Exception error) { startupError = error; }
        finally { File.Delete(ready); }
        if (startupError != null)
        {
            if (!DesktopUpdate.IsCandidate(arguments))
            {
                if (startupError is WebView2RuntimeNotFoundException) ShowWebViewRequirement();
                else MessageBox.Show(this, startupError.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
            Exit();
        }
    }

    private void ShowWebViewRequirement()
    {
        const string download = "https://developer.microsoft.com/en-us/microsoft-edge/webview2/#download-section";
        var answer = MessageBox.Show(this,
            "Для запуска установите Microsoft Edge WebView2 Runtime (Evergreen). После установки запустите Аналитик 1С снова.\n\nОткрыть официальную страницу загрузки Microsoft?",
            Text, MessageBoxButtons.YesNo, MessageBoxIcon.Information);
        if (answer != DialogResult.Yes) return;
        try { OpenExternal(download); }
        catch (Exception) { MessageBox.Show(this, download, Text, MessageBoxButtons.OK, MessageBoxIcon.Information); }
    }

    private bool IsLocal(string source)
    {
        Uri uri;
        return address != null && Uri.TryCreate(source, UriKind.Absolute, out uri) &&
            uri.Scheme == address.Scheme && uri.Host == address.Host && uri.Port == address.Port;
    }

    private static void OpenExternal(string source)
    {
        Uri uri;
        if (Uri.TryCreate(source, UriKind.Absolute, out uri) && (uri.Scheme == "https" || uri.Scheme == "http"))
            Process.Start(new ProcessStartInfo(uri.AbsoluteUri) { UseShellExecute = true });
    }

    private void OnMessage(object sender, CoreWebView2WebMessageReceivedEventArgs e)
    {
        if (!IsLocal(e.Source) || closing) return;
        string message;
        try { message = e.TryGetWebMessageAsString(); }
        catch (ArgumentException) { return; }
        if (message == "task-done") tray.ShowBalloonTip(5000, Text, "Задача завершена", ToolTipIcon.Info);
        if (message == "task-limit") tray.ShowBalloonTip(5000, Text, "Лимит вызовов исчерпан. Задачу можно продолжить.", ToolTipIcon.Warning);
        if (message == "desktop-update:get-state")
        {
            updateListenerReady = true;
            PublishUpdate();
            TrackNoticeTime();
        }
        if (message == "desktop-update:ui-ready")
        {
            updateUiReady = true;
            CheckCandidate();
        }
        if (message == "desktop-update:retry" && update.status == "error" && !restarting)
            CheckForUpdate(true);
        if (message == "desktop-update:restart" && update.status == "ready" && !restarting)
            RestartForUpdate();
        if (message == "desktop-update:release-notes" && installedNotice != null)
        {
            try { OpenExternal(DesktopUpdate.ReleaseNotes(installedNotice.Tag)); }
            catch (Exception error) { MessageBox.Show(this, error.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error); }
        }
    }

    private void CheckCandidate()
    {
        if (candidateReported || !navigationSucceeded || !updateUiReady || !DesktopUpdate.IsCandidate(arguments)) return;
        try
        {
            DesktopUpdate.MarkHealthy(arguments);
            candidateReported = true;
            candidateTag = DesktopUpdate.CandidateTag(arguments);
            if (candidateTag != null) updateTimer.Start();
            else checkTimer.Start();
        }
        catch (Exception error)
        {
            Trace.WriteLine(error);
            Exit();
        }
    }

    private void OnUpdateTick()
    {
        if (candidateTag != null && DesktopUpdate.IsActivated(candidateTag))
        {
            installedNotice = new DesktopUpdate.Snapshot("installed", candidateTag);
            candidateTag = null;
            PublishUpdate();
            TrackNoticeTime();
            checkTimer.Start();
        }
        if (noticeTime.Elapsed < TimeSpan.FromSeconds(60)) return;
        installedNotice = null;
        noticeTime.Stop();
        updateTimer.Stop();
        PublishUpdate();
    }

    private void TrackNoticeTime()
    {
        if (installedNotice != null && Visible && WindowState != FormWindowState.Minimized && updateListenerReady)
            noticeTime.Start();
        else noticeTime.Stop();
    }

    private void PublishUpdate()
    {
        if (updateListenerReady && !closing && !resourcesDisposed)
        {
            var snapshot = restartStatus ?? update;
            if (snapshot.status == "none" && installedNotice != null) snapshot = installedNotice;
            browser.CoreWebView2.PostWebMessageAsJson(json.Serialize(snapshot));
        }
    }

    private async void CheckForUpdate(bool retry)
    {
        if (updateRunning || restarting || closing || (!retry && update.status == "ready")) return;
        updateRunning = true;
        restartStatus = null;
        if (retry)
        {
            update = new DesktopUpdate.Snapshot("none");
            PublishUpdate();
        }
        try
        {
            var progress = new Progress<DesktopUpdate.Snapshot>(snapshot => {
                update = snapshot;
                PublishUpdate();
            });
            var cancellation = lifetime.Token;
            await Task.Run(() => DesktopUpdate.Check(progress, cancellation, retry), cancellation);
        }
        catch (OperationCanceledException) { }
        finally { updateRunning = false; }
    }

    private void OpenWindow()
    {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
        PublishUpdate();
    }

    private async Task Quit()
    {
        if (restarting) return;
        if (address == null) { Exit(); return; }
        try
        {
            string token = await WorkspaceToken();
            using (var response = await PostWorkspace("/api/quit", token)) response.EnsureSuccessStatusCode();
        }
        catch (Exception error) { MessageBox.Show(this, error.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error); }
    }

    private async Task<string> WorkspaceToken()
    {
        var html = await http.GetStringAsync(address);
        var token = Regex.Match(html, "<meta name=\"workspace\" content=\"([^\"]+)\">");
        if (!token.Success) throw new InvalidOperationException("Сервер не предоставил ключ текущего сеанса.");
        return token.Groups[1].Value;
    }

    private async Task<HttpResponseMessage> PostWorkspace(string path, string token)
    {
        using (var request = new HttpRequestMessage(HttpMethod.Post, new Uri(address, path)))
        {
            request.Headers.Add("X-Workspace", token);
            request.Content = new StringContent("{}", Encoding.UTF8, "application/json");
            return await http.SendAsync(request);
        }
    }

    private async void RestartForUpdate()
    {
        restarting = true;
        string tag = update.Tag;
        string token = null;
        Process handoff = null;
        bool reserveAttempted = false;
        bool shutdownRequested = false;
        Exception restartError = null;
        restartStatus = null;
        try
        {
            token = await WorkspaceToken();
            reserveAttempted = true;
            using (var response = await PostWorkspace("/api/update/restart", token))
            {
                if (response.StatusCode == HttpStatusCode.Conflict)
                {
                    restartStatus = new DesktopUpdate.Snapshot("ready", tag, percent: 100,
                        message: "Дождитесь завершения текущего ответа или записи в 1С и повторите перезапуск.");
                    FinishRestart(handoff);
                    return;
                }
                response.EnsureSuccessStatusCode();
            }
            handoff = DesktopUpdate.BeginHandoff(tag);
            shutdownRequested = true;
            using (var response = await PostWorkspace("/api/quit", token)) response.EnsureSuccessStatusCode();
            if (!await Task.Run(() => server.WaitForExit(18000)))
                throw new InvalidOperationException("Сервер не завершил работу для обновления.");
            Exit();
        }
        catch (Exception error) { restartError = error; }
        try
        {
            if (restartError == null) return;
            Trace.WriteLine(restartError);
            if (shutdownRequested && server.HasExited)
            {
                Exit();
                return;
            }
            if (handoff != null && !handoff.HasExited) handoff.Kill();
            if (reserveAttempted)
                using (var response = await PostWorkspace("/api/update/cancel", token)) response.EnsureSuccessStatusCode();
            restartStatus = new DesktopUpdate.Snapshot("ready", tag, percent: 100,
                message: "Не удалось перезапустить приложение. " + restartError.Message);
        }
        catch (Exception cleanupError)
        {
            Trace.WriteLine(cleanupError);
            restartStatus = new DesktopUpdate.Snapshot("ready", tag, percent: 100,
                message: "Не удалось завершить перезапуск. " + cleanupError.Message);
        }
        finally { FinishRestart(handoff); }
    }

    private void FinishRestart(Process handoff)
    {
        if (handoff != null) handoff.Dispose();
        restarting = false;
        if (!closing && !resourcesDisposed && server.HasExited) Exit();
        PublishUpdate();
    }

    private void Exit() { closing = true; Close(); }

    protected override void Dispose(bool disposing)
    {
        if (disposing && !resourcesDisposed)
        {
            resourcesDisposed = true;
            lifetime.Cancel();
            updateTimer.Dispose();
            checkTimer.Dispose();
            activation.Unregister(null);
            tray.Visible = false;
            tray.ContextMenuStrip.Dispose();
            tray.Dispose();
            trayIcon.Dispose();
            openIcon.Dispose();
            quitIcon.Dispose();
            http.Dispose();
            if (server != null)
            {
                if (!server.HasExited) server.Kill();
                server.Dispose();
            }
            lifetime.Dispose();
        }
        base.Dispose(disposing);
        if (disposing) appIcon.Dispose();
    }
}
