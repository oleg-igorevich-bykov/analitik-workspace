using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class Program
{
    internal static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    internal static readonly string Profile = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA") ??
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AnalitikWorkspace");

    [STAThread]
    private static void Main(string[] args)
    {
        if (DesktopUpdate.RunHandoff(args) || DesktopUpdate.Redirect(args)) return;
        bool first;
        using (var activate = new EventWaitHandle(false, EventResetMode.AutoReset, @"Local\AnalitikWorkspace.Activate"))
        using (var mutex = new Mutex(true, @"Local\AnalitikWorkspace.Desktop", out first))
        {
            if (!first) { activate.Set(); return; }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            using (var app = new DesktopWindow(activate, args)) Application.Run(app);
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
    private readonly HttpClient http = new HttpClient(new HttpClientHandler { UseProxy = false });
    private readonly string[] arguments;
    private Process server;
    private Uri address;
    private bool closing;
    private bool resourcesDisposed;

    public DesktopWindow(EventWaitHandle activate, string[] args)
    {
        arguments = args;
        Text = "Аналитик 1С";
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
        tray = new NotifyIcon { Icon = trayIcon, Text = Text, ContextMenuStrip = menu };
        tray.MouseClick += (sender, e) => { if (e.Button == MouseButtons.Left) OpenWindow(); };
        tray.BalloonTipClicked += (sender, e) => OpenWindow();
        var handle = Handle;
        activation = ThreadPool.RegisterWaitForSingleObject(activate,
            (sender, timedOut) => { if (!IsDisposed) BeginInvoke((Action)OpenWindow); }, null, -1, false);
        Shown += async (sender, e) => await Start();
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
            if (await DesktopUpdate.TryStart(arguments)) { Exit(); return; }
            var environment = await CoreWebView2Environment.CreateAsync(null, Path.Combine(Program.Profile, "WebView2"));
            await browser.EnsureCoreWebView2Async(environment);
            string exe = Path.Combine(Program.Root, "server", "AnalitikWorkspaceServer.exe");
            server = Process.Start(new ProcessStartInfo(exe, "--no-browser --ready-file \"" + ready + "\"") {
                WorkingDirectory = Path.GetDirectoryName(exe), UseShellExecute = false, CreateNoWindow = true
            });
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
            };
            browser.CoreWebView2.NavigationCompleted += (sender, e) => {
                if (e.IsSuccess && e.HttpStatusCode == 200) DesktopUpdate.MarkHealthy(arguments);
                else if (DesktopUpdate.IsCandidate(arguments)) BeginInvoke((Action)Exit);
            };
            browser.Source = address;
            tray.Visible = true;
            server.EnableRaisingEvents = true;
            server.Exited += (sender, e) => { if (!IsDisposed) BeginInvoke((Action)Exit); };
            if (server.HasExited) Exit();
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
        if (!IsLocal(e.Source)) return;
        string message;
        try { message = e.TryGetWebMessageAsString(); }
        catch (ArgumentException) { return; }
        if (message == "task-done") tray.ShowBalloonTip(5000, Text, "Задача завершена", ToolTipIcon.Info);
        if (message == "task-limit") tray.ShowBalloonTip(5000, Text, "Лимит вызовов исчерпан. Задачу можно продолжить.", ToolTipIcon.Warning);
    }

    private void OpenWindow()
    {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    private async Task Quit()
    {
        if (address == null) { Exit(); return; }
        try
        {
            var html = await http.GetStringAsync(address);
            var token = Regex.Match(html, "<meta name=\"workspace\" content=\"([^\"]+)\">");
            if (!token.Success) throw new InvalidOperationException("Сервер не предоставил ключ текущего сеанса.");
            using (var request = new HttpRequestMessage(HttpMethod.Post, new Uri(address, "/api/quit")))
            {
                request.Headers.Add("X-Workspace", token.Groups[1].Value);
                request.Content = new StringContent("{}", Encoding.UTF8, "application/json");
                using (var response = await http.SendAsync(request)) response.EnsureSuccessStatusCode();
            }
        }
        catch (Exception error) { MessageBox.Show(this, error.Message, Text, MessageBoxButtons.OK, MessageBoxIcon.Error); }
    }

    private void Exit() { closing = true; Close(); }

    protected override void Dispose(bool disposing)
    {
        if (disposing && !resourcesDisposed)
        {
            resourcesDisposed = true;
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
        }
        base.Dispose(disposing);
        if (disposing) appIcon.Dispose();
    }
}
