// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace HullCFD
{
    internal static class Maintenance
    {
        const string UninstallKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\OpenNAOE-ResistanceCFD";
        static readonly string HostRecord = Path.Combine(Host.Data, "installed.json");
        internal sealed class Installation
        {
            public string Id { get; set; }
            public string Exe { get; set; }
            public bool SeparateShortcut { get; set; }
        }
        [StructLayout(LayoutKind.Sequential)]
        class Memory
        {
            public uint Size = 64, Load;
            public ulong Total, Free, PageTotal, PageFree, VirtualTotal, VirtualFree, Extended;
        }
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GlobalMemoryStatusEx([In, Out] Memory memory);
        static Memory Available()
        {
            var m = new Memory();
            return GlobalMemoryStatusEx(m) ? m : null;
        }
        [DllImport("kernel32.dll", SetLastError = true)]
        static extern bool GetLogicalProcessorInformationEx(int relationship, IntPtr buffer, ref uint length);

        static int PhysicalCores()
        {
            // RelationProcessorCore returns one variable-size record per physical core.
            uint length = 0;
            GetLogicalProcessorInformationEx(0, IntPtr.Zero, ref length);
            if (length < 8 || length > 4 * 1024 * 1024) return 0;
            IntPtr buffer = Marshal.AllocHGlobal((int)length);
            try
            {
                if (!GetLogicalProcessorInformationEx(0, buffer, ref length)) return 0;
                int count = 0;
                for (int offset = 0; offset < length; )
                {
                    if (length - offset < 8) return 0;
                    int size = Marshal.ReadInt32(buffer, offset + 4);
                    if (size < 8 || size > length - offset || Marshal.ReadInt32(buffer, offset) != 0) return 0;
                    offset += size;
                    count++;
                }
                return Math.Min(count, Environment.ProcessorCount);
            }
            finally { Marshal.FreeHGlobal(buffer); }
        }

        static string WslConfigPath()
        {
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".wslconfig");
        }

        internal static long? LimitBytes(string value)
        {
            var match = Regex.Match(value, @"^\s*(\d+)\s*(B|KB|MB|GB|TB)?\s*(?:[#;].*)?$",
                                    RegexOptions.IgnoreCase | RegexOptions.CultureInvariant);
            long number;
            if (!match.Success || !Int64.TryParse(match.Groups[1].Value, out number)) return null;
            string[] units = { "B", "KB", "MB", "GB", "TB" };
            string unit = match.Groups[2].Value.ToUpperInvariant();
            int power = unit.Length == 0 ? 0 : Array.IndexOf(units, unit);
            try { return checked(number * (1L << (10 * power))); }
            catch (OverflowException) { return null; }
        }

        static Dictionary<string, long> ConfiguredLimits(string text)
        {
            var limits = new Dictionary<string, long>(StringComparer.OrdinalIgnoreCase);
            bool active = false, seen = false;
            foreach (string line in Regex.Split(text, "\r?\n"))
            {
                string trimmed = Regex.Replace(line, @"[;#].*$", "").Trim();
                if (trimmed.StartsWith("["))
                {
                    active = String.Equals(trimmed, "[wsl2]", StringComparison.OrdinalIgnoreCase);
                    if (active && seen) throw new IOException("Multiple [wsl2] sections require review.");
                    seen |= active;
                }
                var match = Regex.Match(trimmed, @"^(memory|swap)\s*=\s*(.*)$", RegexOptions.IgnoreCase);
                if (!active || !match.Success) continue;
                string key = match.Groups[1].Value;
                long? bytes = LimitBytes(match.Groups[2].Value);
                if (!bytes.HasValue || limits.ContainsKey(key))
                    throw new IOException("The existing WSL " + key + " setting could not be read unambiguously.");
                limits.Add(key, bytes.Value);
            }
            return limits;
        }

        internal static string Resources()
        {
            var m = Available();
            if (m == null) return null;
            var d = new Dictionary<string, object> {
                { "schema", "shipcfd.windows-resources/1" }, { "captured_utc", DateTime.UtcNow.ToString("o") },
                { "installed_memory_bytes", m.Total }, { "free_memory_bytes", m.Free },
                { "source", "Windows memory API" },
                { "logical_processors", Environment.ProcessorCount }
            };
            int cores = PhysicalCores();
            if (cores > 0) d["physical_cores"] = cores;
            try
            {
                string path = WslConfigPath();
                Host.Plain(path);
                if (File.Exists(path))
                {
                    foreach (var setting in ConfiguredLimits(File.ReadAllText(path)))
                        d["configured_wsl_" + setting.Key.ToLowerInvariant() + "_bytes"] = setting.Value;
                    d["wsl_config_written_unix"] = new DateTimeOffset(File.GetLastWriteTimeUtc(path)).ToUnixTimeSeconds();
                }
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            return Convert.ToBase64String(Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(d)));
        }
        internal static int[] Recommended()
        {
            var m = Available();
            if (m == null)
                return null;
            double gib = m.Total / 1073741824.0;
            if (gib < 6)
                return null;
            int reserve = (int)Math.Max(4, Math.Ceiling(gib / 4));
            return new[] { Math.Max(2, (int)Math.Floor(gib - reserve)),
                           Math.Min(16, (int)Math.Max(4, Math.Ceiling(gib / 4))) };
        }
        internal static bool AdjustMemory()
        {
            int[] plan = Recommended();
            if (plan == null) return false;
            string p = WslConfigPath();
            Host.Plain(p);
            string before = File.Exists(p) ? File.ReadAllText(p) : "";
            var configured = ConfiguredLimits(before);
            var lines = Regex.Split(before, "\r?\n").ToList();
            int start = -1, end = lines.Count;
            for (int i = 0; i < lines.Count; i++)
            {
                string line = Regex.Replace(lines[i], @"[;#].*$", "").Trim();
                if (line.StartsWith("["))
                {
                    if (start >= 0 && end == lines.Count)
                        end = i;
                    if (String.Equals(line, "[wsl2]", StringComparison.OrdinalIgnoreCase))
                    {
                        if (start >= 0)
                            throw new IOException("Multiple [wsl2] sections require manual review.");
                        start = i;
                    }
                }
            }
            if (start < 0)
            {
                start = lines.Count;
                lines.Add("[wsl2]");
                end = lines.Count;
            }
            string[] keys = { "memory", "swap" };
            for (int k = 0; k < keys.Length; k++)
            {
                int pos = -1;
                for (int j = start + 1; j < end; j++)
                    if (Regex.IsMatch(lines[j], @"^\s*" + keys[k] + @"\s*=", RegexOptions.IgnoreCase))
                    {
                        if (pos >= 0)
                            throw new IOException("Duplicate WSL memory settings require manual review.");
                        pos = j;
                    }
                long previous;
                if (configured.TryGetValue(keys[k], out previous) && previous >= ((long)plan[k] << 30))
                    continue;
                string value = keys[k] + "=" + plan[k] + "GB";
                if (pos >= 0)
                {
                    var suffix = Regex.Match(lines[pos], @"\s*[#;].*$");
                    lines[pos] = value + (suffix.Success ? suffix.Value : "");
                }
                else
                {
                    lines.Insert(end, value);
                    end++;
                }
            }
            string result = String.Join(before.Contains("\r\n") ? "\r\n" : "\n", lines);
            if (result == before) return false;
            long swap;
            configured.TryGetValue("swap", out swap);
            long growth = Math.Max(0L, ((long)plan[1] << 30) - swap);
            string swapPath = Path.GetTempPath();
            for (int j = start + 1; j < end; j++)
            {
                var match = Regex.Match(lines[j], @"^\s*swapFile\s*=\s*([^#;]+)", RegexOptions.IgnoreCase);
                if (match.Success) swapPath = match.Groups[1].Value.Trim().Replace(@"\\", @"\");
            }
            if (growth > 0 && new DriveInfo(Path.GetPathRoot(Path.GetFullPath(swapPath))).AvailableFreeSpace < growth + (1L << 30))
                throw new IOException("There is insufficient disk space for the recommended WSL swap allocation.");
            if (File.Exists(p))
            {
                string backup = p + ".opennaoe-" + DateTime.UtcNow.ToString("yyyyMMdd-HHmmss") + "-" +
                                Guid.NewGuid().ToString("N") + ".bak";
                File.Copy(p, backup);
                if (File.ReadAllText(p) != before)
                    throw new IOException("WSL settings changed during setup. The original was preserved.");
            }
            Host.Atomic(p, result);
            return true;
        }
        internal static IEnumerable<string> Shortcuts(bool separate)
        {
            foreach (var f in new[] { Environment.SpecialFolder.DesktopDirectory,
                                      Environment.SpecialFolder.Programs })
            {
                string dir = Environment.GetFolderPath(f);
                if (!String.IsNullOrEmpty(dir) && Directory.Exists(dir))
                    yield return Path.Combine(dir, separate ? "HullCFD (compiled).lnk" : "HullCFD.lnk");
            }
        }
        internal static object Com(object target, string name, BindingFlags flag, params object[] args)
        {
            return target.GetType().InvokeMember(name, flag, null, target, args);
        }
        static void Shortcut(string file, string exe, string previous, bool remove)
        {
            Host.Plain(file);
            if (remove && !File.Exists(file))
                return;
            var t = Type.GetTypeFromProgID("WScript.Shell", true);
            object shell = Activator.CreateInstance(t), link = null;
            try
            {
                link = Com(shell, "CreateShortcut", BindingFlags.InvokeMethod, file);
                string target = (string)Com(link, "TargetPath", BindingFlags.GetProperty);
                string args = (string)Com(link, "Arguments", BindingFlags.GetProperty);
                if (File.Exists(file) &&
                    (!String.Equals(target, exe, StringComparison.OrdinalIgnoreCase) &&
                         !String.Equals(target, previous, StringComparison.OrdinalIgnoreCase) ||
                     args != "--open"))
                    throw new IOException(
                        "An existing shortcut points to a different application and was preserved.");
                if (remove)
                {
                    if (File.Exists(file))
                        File.Delete(file);
                    return;
                }
                Com(link, "TargetPath", BindingFlags.SetProperty, exe);
                Com(link, "Arguments", BindingFlags.SetProperty, "--open");
                Com(link, "Description", BindingFlags.SetProperty, "OpenNAOE Hull Resistance CFD");
                Com(link, "WorkingDirectory", BindingFlags.SetProperty, Host.Data);
                Com(link, "Save", BindingFlags.InvokeMethod);
            }
            finally
            {
                if (link != null)
                    Marshal.FinalReleaseComObject(link);
                Marshal.FinalReleaseComObject(shell);
            }
        }
        static Installation Previous(EngineRecord r)
        {
            if (!File.Exists(HostRecord))
                return null;
            var old = Host.Read<Installation>(HostRecord);
            if (old.Id != r.Id || !Regex.IsMatch(old.Exe ?? "", "^[a-f0-9]{64}$"))
                throw new IOException("The Windows installation record has a different identity.");
            return old;
        }
        static string ExeOf(string digest)
        {
            return Path.Combine(Host.Data, "versions", digest, "HullCFD.exe");
        }
        internal static string InstalledVersion(EngineRecord r)
        {
            using (var key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            {
                if (key != null)
                {
                    if (!Engine.Same(key.GetValue("OpenNAOEIdentity") as string, r.Id))
                        throw new IOException("The Windows registration belongs to a different installation.");
                    var version = key.GetValue("DisplayVersion") as string;
                    if (!String.IsNullOrEmpty(version)) return version;
                }
            }
            return r.ApplicationVersion ?? (r.Application == Package.Receipt ? Package.Version : null);
        }
        internal static void Register(EngineRecord r, Host host, bool alongside)
        {
            var old = Previous(r);
            var exe = Host.StableExe();
            var oldExe = old == null ? null : ExeOf(old.Exe);
            using (var existing = Registry.CurrentUser.OpenSubKey(UninstallKey)) if (
                existing != null && (string)existing.GetValue("OpenNAOEIdentity") !=
                                        r.Id) throw new IOException("An existing application registration " +
                                                                    "belongs to a different installation.");
            using (var k = Registry.CurrentUser.CreateSubKey(UninstallKey))
            {
                k.SetValue("OpenNAOEIdentity", r.Id);
                k.SetValue("DisplayName", "OpenNAOE Hull Resistance CFD");
                k.SetValue("DisplayVersion", Package.Version);
                k.SetValue("Publisher", "OpenNAOE");
                k.SetValue("InstallLocation", Host.Data);
                k.SetValue("DisplayIcon", exe);
                k.SetValue("UninstallString", Host.Quote(exe) + " --remove");
                k.SetValue("ModifyPath", Host.Quote(exe));
            }
            UpdateShortcuts(host, exe, oldExe, alongside);
            Host.Save(HostRecord, new Installation { Id = r.Id, Exe = Host.FileHash(exe), SeparateShortcut = alongside });
        }
        static void UpdateShortcuts(Host host, string exe, string oldExe, bool alongside)
        {
            foreach (string path in Shortcuts(alongside))
            {
                string dir = Path.GetDirectoryName(path);
                try
                {
                    Shortcut(path, exe, oldExe, false);
                }
                catch (Exception e)
                {
                    host.Report("Shortcut: " + e.Message);
                    // Keep a usable, owned launcher if another application occupies the short name.
                    if (!alongside)
                        try { Shortcut(Path.Combine(dir, "HullCFD (compiled).lnk"), exe, oldExe, false); }
                        catch (Exception fallback) { host.Report("Shortcut: " + fallback.Message); }
                    continue;
                }
                if (oldExe == null) continue;
                if (!alongside)
                    try { Shortcut(Path.Combine(dir, "HullCFD (compiled).lnk"), exe, oldExe, true); }
                    catch (Exception e) { host.Report("Shortcut: " + e.Message); }
                try { Shortcut(Path.Combine(dir, "Hull Resistance CFD.lnk"), exe, oldExe, true); }
                catch (Exception e) { host.Report("Shortcut: " + e.Message); }
            }
        }
        internal static void RestoreStandaloneShortcuts(EngineRecord r, Host host)
        {
            var old = Previous(r);
            if (old == null) return;
            using (var key = Registry.CurrentUser.OpenSubKey(UninstallKey))
            {
                if (key == null) return;
                if (!Engine.Same(key.GetValue("OpenNAOEIdentity") as string, r.Id))
                    throw new IOException("The Windows registration belongs to a different installation.");
            }
            string exe = ExeOf(old.Exe);
            Host.Plain(exe);
            if (!File.Exists(exe) || Host.FileHash(exe) != old.Exe)
                throw new IOException("The installed HullCFD launcher could not be verified. Open Setup to repair the installation.");
            UpdateShortcuts(host, exe, exe, false);
            old.SeparateShortcut = false;
            Host.Save(HostRecord, old);
        }
        internal static bool InInstalledDirectory()
        {
            return Host.Self.StartsWith(Path.Combine(Host.Data, "versions") + Path.DirectorySeparatorChar,
                                        StringComparison.OrdinalIgnoreCase);
        }
        internal static void OpenRemovalCopy()
        {
            string dir = Path.Combine(Path.GetTempPath(), "OpenNAOE-HullCFD-" + Guid.NewGuid().ToString("N"));
            Host.Plain(dir);
            Directory.CreateDirectory(dir);
            string path = Path.Combine(dir, "HullCFD.exe");
            File.Copy(Host.Self, path);
            if (Host.FileHash(path) != Host.FileHash(Host.Self))
                throw new IOException("The removal program could not be verified.");
            Process.Start(new ProcessStartInfo(path, "--remove") { UseShellExecute = false }).Dispose();
        }
        static void RemoveProgramCopies()
        {
            string versions = Path.Combine(Host.Data, "versions");
            Host.Plain(versions);
            if (!Directory.Exists(versions))
                return;
            foreach (string dir in Directory.GetDirectories(versions))
            {
                string hash = Path.GetFileName(dir), exe = Path.Combine(dir, "HullCFD.exe");
                if (!Regex.IsMatch(hash, "^[a-f0-9]{64}$"))
                    continue;
                Host.Plain(exe);
                if (File.Exists(exe) && Host.FileHash(exe) == hash &&
                    !String.Equals(exe, Host.Self, StringComparison.OrdinalIgnoreCase))
                    File.Delete(exe);
                if (!Directory.EnumerateFileSystemEntries(dir).Any())
                    Directory.Delete(dir);
            }
        }
        internal static void Remove(Host host, bool full, string backup, Func<string, bool> close = null)
        {
            var engine = new Engine(host);
            var r = Engine.Read();
            var old = Previous(r);
            Program.CloseRunning(host, close,
                                 "Choose Close application in HullCFD before removal to finish any active solve.");
            if (full)
            {
                if (!String.IsNullOrEmpty(backup))
                {
                    engine.Identity(r);
                    if (File.Exists(backup))
                        throw new IOException("Choose a new name for the backup.");
                    host.Step("Backing up the verified Linux engine and its projects");
                    host.Run(Engine.Wsl, new[] { "--export", r.Name, backup }, 3600);
                    if (!File.Exists(backup) || new FileInfo(backup).Length < 1024)
                        throw new IOException("The backup could not be verified.");
                }
                host.Step("Removing the selected private Linux engine");
                engine.RemovePrivate(r);
            }
            if (old != null)
            {
                foreach (var path in Shortcuts(false).SelectMany(p => new[] {
                    p, Path.Combine(Path.GetDirectoryName(p), "HullCFD (compiled).lnk"),
                    Path.Combine(Path.GetDirectoryName(p), "Hull Resistance CFD.lnk") }))
                    try
                    {
                        Shortcut(path, ExeOf(old.Exe), null, true);
                    }
                    catch (Exception e)
                    {
                        host.Report(e.Message);
                    }
                using (var k = Registry.CurrentUser.OpenSubKey(UninstallKey))
                {
                    if (k != null &&
                        ((string)k.GetValue("OpenNAOEIdentity") != r.Id || k.GetSubKeyNames().Length != 0))
                        throw new IOException("The Windows registration changed and was preserved.");
                }
                Registry.CurrentUser.DeleteSubKey(UninstallKey, false);
                File.Delete(HostRecord);
            }
            if (full)
            {
                RemoveProgramCopies();
                foreach (var path in new[] { Engine.RecordPath, Session.PathName,
                                             Path.Combine(Engine.Cache, "ubuntu-24.04.tar.gz"),
                                             Path.Combine(Engine.Cache, "Microsoft-WSL.msi") })
                {
                    Host.Plain(path);
                    if (File.Exists(path))
                        File.Delete(path);
                }
            }
            host.Report(full ? "The private engine and its Windows registration were removed."
                             : "The Windows registration and shortcuts were removed. Your Linux engine and " +
                               "projects were kept.");
        }
    }
}
