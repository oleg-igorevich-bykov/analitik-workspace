using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net.Http;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal static class DesktopUpdate
{
    private const string Exe = "AnalitikWorkspace.exe";
    private const string Archive = "AnalitikWorkspace-win-x64.zip";
    private const string Repository = "oleg-igorevich-bykov/analitik-workspace";
    private const string PublicKey = "release-public-key.xml";
    private static string Versions { get { return Path.Combine(Program.Profile, "DesktopReleases"); } }
    private static string Active { get { return Path.Combine(Versions, "active.txt"); } }
    private static string CurrentKey { get { return Path.Combine(Program.Root, PublicKey); } }

    public sealed class Release
    {
        public string tag_name { get; set; }
        public bool draft { get; set; }
        public bool prerelease { get; set; }
        public Asset[] assets { get; set; }
    }

    public sealed class Asset
    {
        public string name { get; set; }
        public string browser_download_url { get; set; }
    }

    public sealed class Manifest
    {
        public string version { get; set; }
        public string sha256 { get; set; }
    }

    internal sealed class Snapshot
    {
        public string type { get { return "desktop-update"; } }
        public string status { get; private set; }
        public string version { get; private set; }
        public long receivedBytes { get; private set; }
        public long? totalBytes { get; private set; }
        public int? percent { get; private set; }
        public string message { get; private set; }
        internal string Tag;

        internal Snapshot(string status, string tag = null, long received = 0, long? total = null,
            int? percent = null, string message = null)
        {
            this.status = status;
            Tag = tag;
            version = tag != null ? TagVersion(tag).ToString() : null;
            receivedBytes = received;
            totalBytes = total;
            this.percent = percent;
            this.message = message;
        }
    }

    internal static Version ReadVersion(string directory)
    {
        return Version.Parse(File.ReadAllText(Path.Combine(directory, "version.txt")).Trim());
    }

    private static Version TagVersion(string tag)
    {
        Version version;
        if (string.IsNullOrEmpty(tag) || !Version.TryParse(tag.TrimStart('v'), out version)) return null;
        string canonical = version.ToString();
        return tag == canonical || tag == "v" + canonical ? version : null;
    }

    private static Process Start(string file, string arguments)
    {
        return Process.Start(new ProcessStartInfo(file, arguments) {
            WorkingDirectory = Path.GetDirectoryName(file), UseShellExecute = false
        });
    }

    internal static bool IsCandidate(string[] args)
    {
        Guid transaction;
        return args.Length >= 2 && args[0] == "--candidate" && TagVersion(args[1]) != null &&
            (args.Length == 2 || (args.Length == 3 && Guid.TryParseExact(args[2], "N", out transaction)));
    }

    internal static bool Redirect(string[] args)
    {
        if (args.Length != 0 || !File.Exists(Active)) return false;
        try
        {
            Version version = Version.Parse(File.ReadAllText(Active).Trim());
            if (version <= ReadVersion(Program.Root)) return false;
            string target = Path.Combine(Versions, version.ToString(), Exe);
            using (Start(target, "")) return true;
        }
        catch (Exception error) { Trace.WriteLine(error); return false; }
    }

    private static Uri ReleaseFeed()
    {
#if UPDATE_TEST
        var feed = new Uri(Environment.GetEnvironmentVariable("ANALITIK_UPDATE_TEST_FEED") ?? "");
        if (feed.Scheme != "http" || feed.Host != "127.0.0.1" || feed.AbsolutePath != "/releases/latest" ||
            feed.UserInfo.Length != 0 || feed.Query.Length != 0 || feed.Fragment.Length != 0)
            throw new InvalidOperationException("Тестовое обновление требует локальный адрес /releases/latest.");
        return feed;
#else
        return new Uri("https://api.github.com/repos/" + Repository + "/releases/latest");
#endif
    }

    internal static string ReleaseNotes(string tag)
    {
        return "https://github.com/" + Repository + "/releases/tag/" + Uri.EscapeDataString(tag);
    }

    private static Uri AssetUrl(Uri feed, Release release, string name)
    {
        var asset = release.assets.Single(item => item.name == name);
        var uri = new Uri(asset.browser_download_url);
#if UPDATE_TEST
        string origin = feed.GetLeftPart(UriPartial.Authority);
        string prefix = "/releases/download/";
#else
        const string origin = "https://github.com";
        const string prefix = "/" + Repository + "/releases/download/";
#endif
        if (uri.GetLeftPart(UriPartial.Authority) != origin || uri.UserInfo.Length != 0 ||
            uri.AbsolutePath != prefix + release.tag_name + "/" + name ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0)
            throw new InvalidDataException("Некорректный адрес файла релиза.");
        return uri;
    }

    private static string Prepared { get { return Path.Combine(Versions, "prepared"); } }
    private static string Marker(string transaction) { return Path.Combine(Versions, transaction + ".ready"); }
    private static string Failure { get { return Path.Combine(Prepared, "failed"); } }

    private static Manifest VerifyManifest(byte[] content, byte[] signature, Version version)
    {
        using (var rsa = new RSACryptoServiceProvider())
        {
            rsa.PersistKeyInCsp = false;
            rsa.FromXmlString(File.ReadAllText(CurrentKey));
            if (!rsa.VerifyData(content, CryptoConfig.MapNameToOID("SHA256"), signature))
                throw new InvalidDataException("Подпись манифеста обновления не подтверждена.");
        }
        var manifest = new JavaScriptSerializer().Deserialize<Manifest>(Encoding.UTF8.GetString(content));
        if (manifest == null || manifest.version != version.ToString() || string.IsNullOrWhiteSpace(manifest.sha256))
            throw new InvalidDataException("Манифест не соответствует версии обновления.");
        return manifest;
    }

    private static void VerifyArchive(string zip, Manifest manifest, string destination = null)
    {
        using (var file = File.OpenRead(zip))
        using (var sha = SHA256.Create())
        {
            string digest = BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
            if (!string.Equals(digest, manifest.sha256, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("Контрольная сумма архива обновления не совпадает.");
            if (destination != null)
            {
                file.Position = 0;
                using (var archive = new ZipArchive(file, ZipArchiveMode.Read)) archive.ExtractToDirectory(destination);
            }
        }
    }

    private static string ValidatePayload(string directory, Version version)
    {
        string payload = Path.Combine(directory, "AnalitikWorkspace");
        if (ReadVersion(payload) != version || !File.Exists(Path.Combine(payload, Exe)) ||
            File.ReadAllText(Path.Combine(payload, PublicKey)) != File.ReadAllText(CurrentKey))
            throw new InvalidDataException("Распакованный пакет не соответствует версии обновления.");
        return payload;
    }

    private static string ValidatePrepared(string tag, string extractionDirectory = null)
    {
        var version = TagVersion(tag);
        if (version == null || tag != File.ReadAllText(Path.Combine(Prepared, "tag.txt")).Trim())
            throw new InvalidDataException("Подготовленный пакет не соответствует выбранному релизу.");
        var manifest = VerifyManifest(File.ReadAllBytes(Path.Combine(Prepared, "manifest.json")),
            File.ReadAllBytes(Path.Combine(Prepared, "manifest.sig")), version);
        VerifyArchive(Path.Combine(Prepared, Archive), manifest, extractionDirectory);
        return ValidatePayload(extractionDirectory ?? Prepared, version);
    }

    private static async Task<byte[]> Fetch(HttpClient http, Uri uri, CancellationToken cancellation)
    {
        using (var response = await http.GetAsync(uri, cancellation))
        {
            response.EnsureSuccessStatusCode();
            return await response.Content.ReadAsByteArrayAsync();
        }
    }

    private static async Task Download(HttpClient http, Uri uri, string zip, string tag,
        IProgress<Snapshot> progress, CancellationToken cancellation)
    {
        using (var response = await http.GetAsync(uri, HttpCompletionOption.ResponseHeadersRead, cancellation))
        {
            response.EnsureSuccessStatusCode();
            long? total = response.Content.Headers.ContentLength;
            long received = 0;
            var elapsed = Stopwatch.StartNew();
            Report(progress, new Snapshot("downloading", tag, received, total, total > 0 ? (int?)0 : null));
            using (var inactivity = CancellationTokenSource.CreateLinkedTokenSource(cancellation))
            using (inactivity.Token.Register(response.Dispose))
            using (var input = await response.Content.ReadAsStreamAsync())
            using (var output = File.Create(zip))
            {
                var buffer = new byte[128 * 1024];
                while (true)
                {
                    inactivity.CancelAfter(TimeSpan.FromSeconds(20));
                    int count = await input.ReadAsync(buffer, 0, buffer.Length, inactivity.Token);
                    if (count == 0) break;
                    await output.WriteAsync(buffer, 0, count, cancellation);
                    received += count;
                    if (elapsed.ElapsedMilliseconds < 150) continue;
                    int? percent = total > 0 ? (int?)Math.Min(99, received * 100L / total.Value) : null;
                    Report(progress, new Snapshot("downloading", tag, received, total, percent));
                    elapsed.Restart();
                }
            }
            if (total.HasValue && received != total.Value)
                throw new InvalidDataException("Загрузка архива прервалась до получения всех данных.");
            Report(progress, new Snapshot("verifying", tag, received, total, 100));
        }
    }

    private static Snapshot Report(IProgress<Snapshot> progress, Snapshot snapshot)
    {
        if (progress != null) progress.Report(snapshot);
        return snapshot;
    }

    private static Snapshot FailedPrepared(string tag)
    {
        return File.Exists(Failure) ? new Snapshot("error", tag, message: File.ReadAllText(Failure)) : null;
    }

    internal static Snapshot LastFailure()
    {
        try
        {
            if (File.Exists(Failure))
            {
                string tag = File.ReadAllText(Path.Combine(Prepared, "tag.txt")).Trim();
                if (TagVersion(tag) > ReadVersion(Program.Root)) return FailedPrepared(tag);
            }
        }
        catch (IOException error) { Trace.WriteLine(error); }
        catch (UnauthorizedAccessException error) { Trace.WriteLine(error); }
        catch (FormatException error) { Trace.WriteLine(error); }
        return null;
    }

    private static void MarkFailed(string message)
    {
        try { File.WriteAllText(Failure, message); }
        catch (IOException error) { Trace.WriteLine(error); }
        catch (UnauthorizedAccessException error) { Trace.WriteLine(error); }
    }

    internal static async Task<Snapshot> Check(IProgress<Snapshot> progress, CancellationToken cancellation, bool retry)
    {
        if (!File.Exists(CurrentKey)) return new Snapshot("none");
        string tag = null;
        string staging = null;
        Snapshot failed = null;
        try
        {
            var current = ReadVersion(Program.Root);
            if (retry && Directory.Exists(Prepared)) Directory.Delete(Prepared, true);
            if (Directory.Exists(Prepared))
            {
                tag = File.ReadAllText(Path.Combine(Prepared, "tag.txt")).Trim();
                if (TagVersion(tag) <= current) { Directory.Delete(Prepared, true); tag = null; }
                else
                {
                    failed = FailedPrepared(tag);
                    if (failed == null)
                    {
                        try { ValidatePrepared(tag); }
                        catch (Exception error)
                        {
                            Trace.WriteLine(error);
                            MarkFailed(error.Message);
                            return Report(progress, new Snapshot("error", tag, message: error.Message));
                        }
                        return Report(progress, new Snapshot("ready", tag, percent: 100));
                    }
                }
            }
            var feed = ReleaseFeed();
            using (var handler = new HttpClientHandler())
            {
#if UPDATE_TEST
                handler.UseProxy = false;
                handler.AllowAutoRedirect = false;
#endif
                using (var http = new HttpClient(handler) {
                    Timeout = TimeSpan.FromSeconds(10), MaxResponseContentBufferSize = 1024 * 1024
                })
                {
                    http.DefaultRequestHeaders.UserAgent.ParseAdd("AnalitikWorkspace-Desktop");
                    var release = new JavaScriptSerializer().Deserialize<Release>(
                        Encoding.UTF8.GetString(await Fetch(http, feed, cancellation)));
                    var next = TagVersion(release.tag_name);
                    if (release.draft || release.prerelease || next == null || next <= current ||
                        (failed != null && next <= TagVersion(failed.Tag)))
                        return Report(progress, failed ?? new Snapshot("none"));
                    tag = release.tag_name;
                    Report(progress, new Snapshot("available", tag, percent: 0));
                    var content = await Fetch(http, AssetUrl(feed, release, "manifest.json"), cancellation);
                    var signature = await Fetch(http, AssetUrl(feed, release, "manifest.sig"), cancellation);
                    var manifest = VerifyManifest(content, signature, next);
                    Directory.CreateDirectory(Versions);
                    staging = Path.Combine(Versions, Path.GetRandomFileName());
                    Directory.CreateDirectory(staging);
                    string zip = Path.Combine(staging, Archive);
                    await Download(http, AssetUrl(feed, release, Archive), zip, tag, progress, cancellation);
                    VerifyArchive(zip, manifest, staging);
                    ValidatePayload(staging, next);
                    File.WriteAllBytes(Path.Combine(staging, "manifest.json"), content);
                    File.WriteAllBytes(Path.Combine(staging, "manifest.sig"), signature);
                    File.WriteAllText(Path.Combine(staging, "tag.txt"), tag);
                    cancellation.ThrowIfCancellationRequested();
                    if (failed != null) Directory.Delete(Prepared, true);
                    Directory.Move(staging, Prepared);
                    staging = null;
                    return Report(progress, new Snapshot("ready", tag, percent: 100));
                }
            }
        }
        catch (Exception error)
        {
            Trace.WriteLine(error);
            cancellation.ThrowIfCancellationRequested();
            if (failed != null && failed.Tag == tag) return Report(progress, failed);
            string reason = error is InvalidDataException ? error.Message :
                "Проверьте подключение и доступ к файлам обновления. " + error.Message;
            return Report(progress, new Snapshot("error", TagVersion(tag) == null ? null : tag, message: reason));
        }
        finally
        {
            if (staging != null)
                try { Directory.Delete(staging, true); }
                catch (IOException error) { Trace.WriteLine(error); }
                catch (UnauthorizedAccessException error) { Trace.WriteLine(error); }
        }
    }

    internal static Process BeginHandoff(string tag)
    {
        return Start(Path.Combine(Program.Root, Exe), "--handoff " + Process.GetCurrentProcess().Id +
            " " + tag + " " + Guid.NewGuid().ToString("N"));
    }

    internal static void MarkHealthy(string[] args)
    {
        if (!IsCandidate(args) || TagVersion(args[1]) != ReadVersion(Program.Root)) return;
        // Earlier releases expect a version-specific marker after their first navigation.
        File.WriteAllText(Marker(args.Length == 3 ? args[2] : args[1]), "ready");
    }

    internal static string CandidateTag(string[] args)
    {
        if (args.Length == 3) return args[1];
        try
        {
            string tag = File.ReadAllText(Path.Combine(Program.Root, "release-tag.txt")).Trim();
            return TagVersion(tag) == TagVersion(args[1]) ? tag : null;
        }
        catch (IOException) { return null; }
    }

    internal static bool IsActivated(string tag)
    {
        try { return File.ReadAllText(Active).Trim() == TagVersion(tag).ToString(); }
        catch (IOException) { return false; }
    }

    private static void Activate(string version)
    {
        string pending = Active + ".new";
        File.WriteAllText(pending, version);
        if (File.Exists(Active)) File.Replace(pending, Active, null);
        else File.Move(pending, Active);
    }

    internal static bool HandoffNeedsFallback(string[] args)
    {
        if (args.Length != 4 || args[0] != "--handoff") return false;
        int oldPid;
        Guid transaction;
        var version = TagVersion(args[2]);
        if (!int.TryParse(args[1], out oldPid) || oldPid <= 0 || version == null ||
            !Guid.TryParseExact(args[3], "N", out transaction)) return false;
        try
        {
            using (var old = Process.GetProcessById(oldPid))
                if (!old.WaitForExit(35000)) return false;
        }
        catch (ArgumentException) { }
        return !Install(args[2], args[3]);
    }

    internal static void OpenPrevious()
    {
        using (Start(Path.Combine(Program.Root, Exe), "--skip-update")) { }
    }

    internal static bool Install(string tag, string transaction)
    {
        var version = TagVersion(tag);
        string marker = Marker(transaction);
        string target = Path.Combine(Versions, version.ToString());
        string extraction = Path.Combine(Versions, Path.GetRandomFileName());
        Process candidate = null;
        bool activated = false;
        string failure = "Новая версия не запустилась. Возвращена предыдущая версия.";
        try
        {
            if (version <= ReadVersion(Program.Root) || IsActivated(tag))
                throw new InvalidOperationException("Подготовленная версия больше не является обновлением.");
            Directory.CreateDirectory(extraction);
            string payload = ValidatePrepared(tag, extraction);
            if (Directory.Exists(target)) Directory.Delete(target, true);
            Directory.Move(payload, target);
            candidate = Start(Path.Combine(target, Exe), "--candidate " + tag + " " + transaction);
            var deadline = Stopwatch.StartNew();
            while (!candidate.HasExited && deadline.Elapsed < TimeSpan.FromMinutes(3) && !File.Exists(marker))
                Thread.Sleep(200);
            if (!candidate.HasExited && File.Exists(marker))
            {
                Activate(version.ToString());
                activated = true;
            }
        }
        catch (Exception error)
        {
            if (error is InvalidDataException) failure = error.Message + " Возвращена предыдущая версия.";
            Trace.WriteLine(error);
        }
        finally
        {
            if (candidate != null)
            {
                if (!activated && !candidate.HasExited)
                {
                    try
                    {
                        using (var kill = Process.Start(new ProcessStartInfo(
                            Path.Combine(Environment.SystemDirectory, "taskkill.exe"),
                            "/PID " + candidate.Id + " /T /F") { UseShellExecute = false, CreateNoWindow = true }))
                            kill.WaitForExit(5000);
                    }
                    catch (Exception error) { Trace.WriteLine(error); }
                }
                candidate.Dispose();
            }
            try { File.Delete(marker); }
            catch (IOException error) { Trace.WriteLine(error); }
            try { if (Directory.Exists(extraction)) Directory.Delete(extraction, true); }
            catch (IOException error) { Trace.WriteLine(error); }
            catch (UnauthorizedAccessException error) { Trace.WriteLine(error); }
        }
        if (!activated) MarkFailed(failure);
        return activated;
    }
}
