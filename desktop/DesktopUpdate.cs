using System;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Linq;
using System.Net.Http;
using System.Security.Cryptography;
using System.Threading.Tasks;
using System.Web.Script.Serialization;

internal static class DesktopUpdate
{
    private const string Exe = "AnalitikWorkspace.exe";
    private const string Archive = "AnalitikWorkspace-win-x64.zip";
    private const string Releases = "https://api.github.com/repos/oleg-igorevich-bykov/analitik-workspace/releases/latest";
    private static string Versions { get { return Path.Combine(Program.Profile, "DesktopReleases"); } }
    private static string Active { get { return Path.Combine(Versions, "active.txt"); } }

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

    private static Version ReadVersion(string directory)
    {
        return Version.Parse(File.ReadAllText(Path.Combine(directory, "version.txt")).Trim());
    }

    private static string Quote(string value) { return "\"" + value + "\""; }

    private static Process Start(string file, string arguments)
    {
        return Process.Start(new ProcessStartInfo(file, arguments) {
            WorkingDirectory = Path.GetDirectoryName(file), UseShellExecute = false
        });
    }

    public static bool IsCandidate(string[] args) { return args.Length == 2 && args[0] == "--candidate"; }

    public static bool Redirect(string[] args)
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

    private static Uri AssetUrl(Release release, string name)
    {
        var asset = release.assets.Single(item => item.name == name);
        var uri = new Uri(asset.browser_download_url);
        const string prefix = "/oleg-igorevich-bykov/analitik-workspace/releases/download/";
        if (uri.Scheme != "https" || uri.Host != "github.com" ||
            uri.AbsolutePath != prefix + release.tag_name + "/" + name)
            throw new InvalidDataException("Некорректный адрес файла релиза.");
        return uri;
    }

    public static async Task<bool> TryStart(string[] args)
    {
        string publicKey = Path.Combine(Program.Root, "release-public-key.xml");
        if (args.Length != 0 || !File.Exists(publicKey)) return false;
        string staging = null;
        try
        {
            var json = new JavaScriptSerializer();
            using (var http = new HttpClient { Timeout = TimeSpan.FromSeconds(5) })
            {
                http.DefaultRequestHeaders.UserAgent.ParseAdd("AnalitikWorkspace-Desktop");
                var release = json.Deserialize<Release>(await http.GetStringAsync(Releases));
                Version next;
                if (release.draft || release.prerelease || !Version.TryParse(release.tag_name.TrimStart('v'), out next) ||
                    next <= ReadVersion(Program.Root)) return false;
                string target = Path.Combine(Versions, next.ToString());
                if (Directory.Exists(target)) return false;
                var manifestBytes = await http.GetByteArrayAsync(AssetUrl(release, "manifest.json"));
                var signature = await http.GetByteArrayAsync(AssetUrl(release, "manifest.sig"));
                using (var rsa = new RSACryptoServiceProvider())
                {
                    rsa.PersistKeyInCsp = false;
                    rsa.FromXmlString(File.ReadAllText(publicKey));
                    if (!rsa.VerifyData(manifestBytes, CryptoConfig.MapNameToOID("SHA256"), signature)) return false;
                }
                var manifest = json.Deserialize<Manifest>(System.Text.Encoding.UTF8.GetString(manifestBytes));
                if (manifest.version != next.ToString()) return false;
                Directory.CreateDirectory(Versions);
                staging = Path.Combine(Versions, "download-" + Guid.NewGuid().ToString("N"));
                Directory.CreateDirectory(staging);
                string zip = Path.Combine(staging, Archive);
                using (var response = await http.GetAsync(AssetUrl(release, Archive), HttpCompletionOption.ResponseHeadersRead))
                using (var file = File.Create(zip))
                {
                    response.EnsureSuccessStatusCode();
                    await response.Content.CopyToAsync(file);
                }
                using (var file = File.OpenRead(zip))
                using (var sha = SHA256.Create())
                {
                    string digest = BitConverter.ToString(sha.ComputeHash(file)).Replace("-", "");
                    if (!string.Equals(digest, manifest.sha256, StringComparison.OrdinalIgnoreCase)) return false;
                }
                string unpacked = Path.Combine(staging, "unpacked");
                ZipFile.ExtractToDirectory(zip, unpacked);
                string payload = Path.Combine(unpacked, "AnalitikWorkspace");
                if (ReadVersion(payload) != next || !File.Exists(Path.Combine(payload, Exe)) ||
                    File.ReadAllText(Path.Combine(payload, "release-public-key.xml")) != File.ReadAllText(publicKey)) return false;
                Directory.Move(payload, target);
                using (Start(Path.Combine(Program.Root, Exe), "--handoff " + Process.GetCurrentProcess().Id + " " + next)) return true;
            }
        }
        catch (Exception error) { Trace.WriteLine(error); return false; }
        finally { if (staging != null) try { Directory.Delete(staging, true); } catch (IOException) { } }
    }

    public static void MarkHealthy(string[] args)
    {
        if (IsCandidate(args)) File.WriteAllText(Path.Combine(Versions, Version.Parse(args[1]) + ".ready"), "ready");
    }

    public static bool RunHandoff(string[] args)
    {
        if (args.Length != 3 || args[0] != "--handoff") return false;
        try
        {
            try { using (var old = Process.GetProcessById(int.Parse(args[1]))) if (!old.WaitForExit(15000)) return true; }
            catch (ArgumentException) { }
            var version = Version.Parse(args[2]).ToString();
            var marker = Path.Combine(Versions, version + ".ready");
            File.Delete(marker);
            using (var candidate = Start(Path.Combine(Versions, version, Exe), "--candidate " + version))
            {
                var deadline = DateTime.UtcNow.AddMinutes(3);
                while (!candidate.HasExited && DateTime.UtcNow < deadline && !File.Exists(marker))
                    System.Threading.Thread.Sleep(200);
                if (!candidate.HasExited && File.Exists(marker))
                {
                    var pending = Active + ".new";
                    File.WriteAllText(pending, version);
                    if (File.Exists(Active)) File.Replace(pending, Active, null);
                    else File.Move(pending, Active);
                    return true;
                }
                if (!candidate.HasExited)
                {
                    using (var kill = Start(Path.Combine(Environment.SystemDirectory, "taskkill.exe"),
                        "/PID " + candidate.Id + " /T /F")) kill.WaitForExit(5000);
                }
            }
        }
        catch (Exception error) { Trace.WriteLine(error); }
        using (Start(Path.Combine(Program.Root, Exe), "--skip-update")) return true;
    }
}
