// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using Microsoft.Win32;

namespace HullCFD
{
    internal sealed class WindowsRestartRequired : IOException
    {
        internal WindowsRestartRequired() : base("Restart Windows and sign back into the same account to continue setup.") {}
    }

    internal sealed class EngineRecord
    {
        public string Id { get; set; }
        public string Name { get; set; }
        public string RegistryId { get; set; }
        public string Phase { get; set; }
        public string Application { get; set; }
        public string ApplicationVersion { get; set; }
        public string Before { get; set; }
    }

    internal sealed class Engine
    {
        internal const string Prefix = "OpenNAOE-ResistanceCFD";
        internal const string Workspace = "/home/opennaoe/.local/share/OpenNAOE-HullCFD/workspace";
        internal const string Installed = "/opt/opennaoe-hullcfd/current/app/hullcfd";
        internal static readonly string Wsl = Path.Combine(Host.Sys, "wsl.exe");
        internal static readonly string RecordPath = Path.Combine(Host.Data, "engine.json");
        internal static readonly string Cache = Path.Combine(Host.Data, "downloads");
        const string RegistryRoot = @"Software\Microsoft\Windows\CurrentVersion\Lxss";
        readonly Host host;
        internal Engine(Host host)
        {
            this.host = host;
        }
        internal static string Location(EngineRecord r)
        {
            return Path.Combine(Host.Data, "runtimes", r.Name);
        }
        internal static string Normal(string path)
        {
            if (String.IsNullOrWhiteSpace(path))
                throw new InvalidDataException("A WSL registration has no storage path.");
            if (path.StartsWith(@"\\?\", StringComparison.Ordinal))
                path = path.Substring(4);
            if (!Path.IsPathRooted(path))
                throw new InvalidDataException("A WSL registration has a relative storage path.");
            return Path.GetFullPath(path).TrimEnd('\\');
        }
        internal static bool Same(string a, string b)
        {
            return String.Equals(a, b, StringComparison.OrdinalIgnoreCase);
        }
        internal static bool Overlaps(string a, string b)
        {
            return Same(a, b) || a.StartsWith(b + "\\", StringComparison.OrdinalIgnoreCase) ||
                   b.StartsWith(a + "\\", StringComparison.OrdinalIgnoreCase);
        }
        internal sealed class Registration
        {
            internal string Id, Name, Path;
            internal int Version;
        }
        internal static List<Registration> Registrations()
        {
            var result = new List<Registration>();
            using (var root = Registry.CurrentUser.OpenSubKey(RegistryRoot))
            {
                if (root == null)
                    return result;
                foreach (string id in root.GetSubKeyNames())
                    using (var item = root.OpenSubKey(id))
                    {
                        if (item == null)
                            throw new IOException("A Linux registration changed during setup. Try again.");
                        string name = item.GetValue("DistributionName") as string;
                        if (String.IsNullOrEmpty(name))
                            throw new InvalidDataException("A WSL registration has no name.");
                        result.Add(
                            new Registration { Id = id, Name = name,
                                               Path = Normal(item.GetValue("BasePath") as string),
                                               Version = Convert.ToInt32(item.GetValue("Version", 0)) });
                    }
            }
            return result;
        }
        internal static EngineRecord Read()
        {
            var r = Host.Read<EngineRecord>(RecordPath);
            if (r == null || !Regex.IsMatch(r.Id ?? "", "^[0-9a-f]{32}$") ||
                (r.Name != Prefix && r.Name != Prefix + "-" + r.Id) ||
                !new[] { "planned", "imported", "marked", "ready" }.Contains(r.Phase))
                throw new InvalidDataException("The saved engine identity could not be verified.");
            Host.Plain(Location(r));
            return r;
        }
        static Registration Match(EngineRecord r, bool mustExist)
        {
            Host.Plain(Location(r));
            var all = Registrations();
            var path = Normal(Location(r));
            var hits = all.Where(x => Same(x.Name, r.Name) || Overlaps(x.Path, path)).ToList();
            if (!mustExist && hits.Count == 0)
                return null;
            if (hits.Count != 1 || hits[0].Name != r.Name || !Same(hits[0].Path, path) ||
                hits[0].Version != 2 || (r.RegistryId != null && !Same(hits[0].Id, r.RegistryId)) ||
                (r.Before ?? "").Split(new[] { '|' }).Any(id => Same(id, hits[0].Id)))
                throw new InvalidDataException(
                    "The private Linux registration, path or identity differs. Its disk has been preserved.");
            return hits[0];
        }
        internal string Guest(EngineRecord r, string user, string[] args, int seconds = 90,
                              Stream input = null, bool progress = false)
        {
            Match(r, true);
            return host.Run(Wsl,
                            new[] { "--distribution", r.Name, "--user", user, "--cd", "/", "--exec" }
                                .Concat(args)
                                .ToArray(),
                            seconds, input, progress);
        }
        internal static bool IsRunning(Host host, string name)
        {
            return Listed(host.Run(Wsl, new[] { "--list", "--running", "--quiet" }, 45), name);
        }
        internal static bool Listed(string names, string name)
        {
            return names.Split(new[] { '\r', '\n' }, StringSplitOptions.RemoveEmptyEntries)
                .Any(s => Same(s.Trim().TrimStart('\uFEFF'), name));
        }
        static bool RemovalConfirmed(EngineRecord r)
        {
            var path = Normal(Location(r));
            for (int check = 0; check < 6; check++)
            {
                if (!Registrations().Any(x => Same(x.Id, r.RegistryId) || Same(x.Name, r.Name) ||
                                              Overlaps(x.Path, path)))
                    return true;
                if (check < 5)
                    System.Threading.Thread.Sleep(400);
            }
            return false;
        }
        internal void RemovePrivate(EngineRecord r)
        {
            for (int attempt = 1; ; attempt++)
            {
                bool unregisterIssued = false;
                string action = "reading the private Linux identity";
                try
                {
                    Identity(r);
                    action = "checking the state of the private engine";
                    if (IsRunning(host, r.Name))
                    {
                        action = "stopping the private engine";
                        CheckRegistration(r);
                        host.Run(Wsl, new[] { "--terminate", r.Name }, 90);
                    }
                    action = "unregistering the private engine";
                    CheckRegistration(r);
                    unregisterIssued = true;
                    host.Run(Wsl, new[] { "--unregister", r.Name }, 900);
                }
                catch (CommandExitException error)
                {
                    if (unregisterIssued && RemovalConfirmed(r))
                        return;
                    if (attempt == 2)
                        throw new IOException("WSL failed while " + action + " for " + r.Name + ". " +
                                              error.Message + " Reopen setup and choose Remove to retry.", error);
                    CheckRegistration(r);
                    host.Step("WSL reported a problem while " + action +
                              ". Rechecking the private engine before retrying.");
                    System.Threading.Thread.Sleep(1500);
                    continue;
                }
                if (!RemovalConfirmed(r))
                    throw new IOException("WSL has not confirmed removal of the private engine.");
                return;
            }
        }
        internal void CheckRegistration(EngineRecord r)
        {
            Match(r, true);
        }
        internal void Identity(EngineRecord r)
        {
            if (String.IsNullOrEmpty(r.RegistryId) ||
                Guest(r, "root", new[] { "/bin/cat", "/etc/opennaoe-environment-id" }) != r.Id)
                throw new InvalidDataException("The Linux identity differs from its installation record. " +
                                               "The environment was preserved.");
        }
        internal static void CheckWindows()
        {
            if (Environment.OSVersion.Platform != PlatformID.Win32NT || !Environment.Is64BitOperatingSystem)
                throw new PlatformNotSupportedException(
                    "This installer requires 64-bit Windows on an x64 computer.");
            using (var k = Registry.LocalMachine.OpenSubKey(@"SOFTWARE\Microsoft\Windows NT\CurrentVersion"))
            {
                int build = Int32.Parse(Convert.ToString(k.GetValue("CurrentBuildNumber")));
                int revision = Convert.ToInt32(k.GetValue("UBR", 0));
                if (build < 19043 || (build <= 19045 && revision < 2311) ||
                    (build == 22000 && revision < 1281))
                    throw new PlatformNotSupportedException("Update Windows before installing WSL 2.");
            }
            using (var k = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Control\Session " +
                                                            @"Manager\Environment")) if (
                k == null ||
                !Same(Convert.ToString(k.GetValue("PROCESSOR_ARCHITECTURE")),
                      "AMD64")) throw new PlatformNotSupportedException("The compiled application is for " +
                                                                        "x64 Windows.");
        }
        internal bool WslReady()
        {
            if (!File.Exists(Wsl) || !PackageRegistered())
                return false;
            try
            {
                host.Run(Wsl, new[] { "--version" }, 35);
                host.Run(Wsl, new[] { "--status" }, 45);
                return true;
            }
            catch (IOException)
            {
                return false;
            }
        }
        static int ElevatedProgram(string file, string[] args)
        {
            var info = new ProcessStartInfo(file, Host.CommandLine(args)) {
                UseShellExecute = false, CreateNoWindow = true, WorkingDirectory = Host.Sys
            };
            using (var p = Process.Start(info))
            {
                if (!p.WaitForExit(1200000))
                    throw new TimeoutException("Windows servicing is still running.");
                if (p.ExitCode != 0 && p.ExitCode != 3010 && p.ExitCode != 1641)
                    throw new Win32Exception(p.ExitCode, Path.GetFileName(file) + " returned 0x" +
                                                         p.ExitCode.ToString("X8") + ". " + new Win32Exception(p.ExitCode).Message);
                return p.ExitCode;
            }
        }
        const string VirtualMachine = "VirtualMachinePlatform";
        const string LinuxSubsystem = "Microsoft-Windows-Subsystem-Linux";
        static bool Administrator()
        {
            using (var id = WindowsIdentity.GetCurrent())
                return new WindowsPrincipal(id).IsInRole(WindowsBuiltInRole.Administrator);
        }
        static bool PackageRegistered()
        {
            using (var service = Registry.LocalMachine.OpenSubKey(@"SYSTEM\CurrentControlSet\Services\WslService"))
                return service != null;
        }
        string FeatureState(string feature)
        {
            var dism = Path.Combine(Host.Sys, "dism.exe");
            var output = host.Run(dism, new[] { "/English", "/Online", "/Get-FeatureInfo", "/FeatureName:" + feature }, 90);
            var match = Regex.Match(output, @"(?im)^\s*State[ \t]*:[ \t]*([^\r\n]+)");
            if (!match.Success)
                throw new IOException("Windows did not return the state of " + feature + ".");
            string state = match.Groups[1].Value.Trim();
            host.Report(feature + " is " + state + ".");
            return state;
        }
        internal static bool PendingFeature(string state)
        {
            return Same(state, "Enable Pending") || Same(state, "Disable Pending");
        }
        int EnableFeatures()
        {
            var args = new List<string> { "/English", "/Online", "/Enable-Feature", "/All", "/NoRestart", "/Quiet" };
            int switchesOnly=args.Count;
            foreach (var feature in new[] { VirtualMachine, LinuxSubsystem })
            {
                var state = FeatureState(feature);
                if (PendingFeature(state))
                    return 3010;
                if (Same(state, "Enabled"))
                    continue;
                if (!state.StartsWith("Disabled", StringComparison.OrdinalIgnoreCase) && !Same(state, "Removed"))
                    throw new IOException("Review the Windows feature state for " + feature + ": " + state);
                args.Add("/FeatureName:" + feature);
            }
            if (args.Count == switchesOnly)
                return 0;
            host.Report("Enabling the Windows features for WSL 2.");
            int result = ElevatedProgram(Path.Combine(Host.Sys, "dism.exe"), args.ToArray());
            if (result == 3010 || result == 1641)
                return 3010;
            foreach (var feature in new[] { VirtualMachine, LinuxSubsystem })
            {
                string state = FeatureState(feature);
                if (PendingFeature(state))
                    return 3010;
                if (!Same(state, "Enabled"))
                    throw new IOException("Windows could not enable " + feature + ".");
            }
            return 0;
        }
        static string PackageStage()
        {
            return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                                "OpenNAOE", "WSL Setup", Package.WslSha);
        }
        static string ServicingLog(Guid attempt)
        {
            return Path.Combine(PackageStage(), "wsl-install-" + attempt.ToString("N") + ".log");
        }
        internal int Enable(string sid, Guid attempt)
        {
            CheckWindows();
            if (sid != Host.Account || !Administrator())
                throw new UnauthorizedAccessException("Approve Windows setup using the same Windows account.");
            if (EnableFeatures() == 3010)
                return 3010;
            if (HasPackage())
                return 0;
            var stage = PackageStage();
            Host.Plain(stage);
            Directory.CreateDirectory(stage);
            string staged = Path.Combine(stage, Package.WslFile);
            Host.Plain(staged);
            // Keep the original MSI name and its source available for subsequent Windows repairs.
            // Only an administrator can change the protected copy after verification.
            if (!File.Exists(staged))
            {
                var downloaded = Path.Combine(Cache, "Microsoft-WSL.msi");
                Host.Plain(downloaded);
                var temporary = Path.Combine(stage, attempt.ToString("N") + ".tmp");
                try
                {
                    File.Copy(downloaded, temporary, false);
                    if (Host.FileHash(temporary) != Package.WslSha)
                        throw new InvalidDataException("The Microsoft WSL installer failed verification.");
                    try { File.Move(temporary, staged); }
                    catch (IOException) { if (!File.Exists(staged)) throw; }
                }
                finally { if (File.Exists(temporary)) File.Delete(temporary); }
            }
            if (Host.FileHash(staged) != Package.WslSha)
                throw new InvalidDataException("The protected Microsoft WSL installer failed verification.");
            // Windows Installer opens its database with its own sharing mode.
            // It retains access to the protected source even when a servicing action outlives setup.
            string log = ServicingLog(attempt);
            Host.Plain(log);
            host.Report("Installing the verified Microsoft WSL package.");
            int result = ElevatedProgram(Path.Combine(Host.Sys, "msiexec.exe"),
                new[] { "/i", staged, "/qn", "/norestart", "REBOOT=ReallySuppress", "/L*v!", log });
            return result == 0 ? 0 : 3010;
        }
        bool HasPackage()
        {
            try
            {
                return PackageRegistered() && File.Exists(Wsl) && host.Run(Wsl, new[] { "--version" }, 30).Length > 0;
            }
            catch (IOException)
            {
                return false;
            }
        }
        const string RunOnceKey = @"Software\Microsoft\Windows\CurrentVersion\RunOnce";
        const string ResumeName = "OpenNAOE-ResistanceCFD-Resume";
        static bool OurResume(string value, string exe)
        {
            if (Same(value, Host.Quote(exe) + " --resume"))
                return true;
            var match = Regex.Match(value ?? "", "^\"([^\"]+)\" --resume$");
            if (!match.Success)
                return false;
            string previous = match.Groups[1].Value;
            if (!Path.IsPathRooted(previous) || !File.Exists(previous))
                return false;
            string folder = Path.GetDirectoryName(previous);
            if (folder == null)
                return false;
            string digest = Path.GetFileName(folder);
            if (!Regex.IsMatch(digest ?? "", "^[0-9a-f]{64}$") ||
                !Same(previous, Path.Combine(Host.Data, "versions", digest, "HullCFD.exe")))
                return false;
            Host.Plain(previous);
            return Host.FileHash(previous) == digest;
        }
        internal static void ClearResume(string exe)
        {
            using (var key = Registry.CurrentUser.OpenSubKey(RunOnceKey, true))
            {
                if (key != null && OurResume(key.GetValue(ResumeName) as string, exe))
                    key.DeleteValue(ResumeName, false);
            }
        }
        void PrepareWindows(string exe)
        {
            if (WslReady())
            {
                ClearResume(exe);
                return;
            }
            host.Step("Preparing Windows Subsystem for Linux. Windows may ask for administrator approval.");
            if (!HasPackage())
                host.Download(Package.WslUri, Package.WslSha, Path.Combine(Cache, "Microsoft-WSL.msi"));
            using (var key = Registry.CurrentUser.CreateSubKey(RunOnceKey))
            {
                var existing = key.GetValue(ResumeName) as string;
                string command = Host.Quote(exe) + " --resume";
                if (existing != null && !OurResume(existing, exe))
                    throw new IOException("Another setup is already scheduled at sign-in. Open the installer " +
                                          "that requested the restart.");
                key.SetValue(ResumeName, command);
                Guid attempt = Guid.NewGuid();
                host.Report("Windows Installer details, if WSL needs installation: " + ServicingLog(attempt));
                int result;
                if (Administrator())
                    result = Enable(Host.Account, attempt);
                else
                {
                    var info = new ProcessStartInfo(exe, "--enable-wsl " + Host.Quote(Host.Account) + " " + attempt.ToString("N")) {
                        UseShellExecute = true, Verb = "runas"
                    };
                    using (var child = Process.Start(info))
                    {
                        if (!child.WaitForExit(1250000))
                            throw new TimeoutException("Windows is still preparing WSL. Reopen setup after it finishes.");
                        result = child.ExitCode;
                    }
                }
                if (result == 3010 || result == 1641)
                    throw new WindowsRestartRequired();
                if (result != 0)
                    throw new Win32Exception(result, "Windows setup returned 0x" + result.ToString("X8") + ". " +
                                                     new Win32Exception(result).Message);
                if (!WslReady())
                    throw new IOException("Windows finished servicing but WSL 2 is not ready. Restart Windows and reopen setup.");
                ClearResume(exe);
            }
        }
        EngineRecord NewRecord(bool separate = false)
        {
            var all = Registrations();
            var r = new EngineRecord { Id = Guid.NewGuid().ToString("N"), Name = Prefix, Phase = "planned",
                                       Before = String.Join("|", all.Select(x => x.Id)) };
            if (separate || all.Any(x => Same(x.Name, r.Name)) || Directory.Exists(Location(r)))
                r.Name = Prefix + "-" + r.Id;
            if (all.Any(x => Same(x.Name, r.Name) || Overlaps(x.Path, Normal(Location(r)))) ||
                Directory.Exists(Location(r)) || File.Exists(Location(r)))
                throw new IOException("The proposed private storage is already in use.");
            Host.Plain(Location(r));
            Host.Save(RecordPath, r);
            return r;
        }
        EngineRecord Import()
        {
            var r = File.Exists(RecordPath) ? Read() : NewRecord();
            if (r.Phase == "planned")
            {
                if (Match(r, false) != null || (Directory.Exists(Location(r)) &&
                                                Directory.GetFileSystemEntries(Location(r)).Length != 0))
                {
                    // An interrupted import did not earn the Linux marker. Keep its registration and disk.
                    Host.Save(Path.Combine(Host.Data, "incomplete-" + r.Id + ".json"), r);
                    host.Report(
                        "The unfinished import was retained. Setup is using a new, separate Linux location.");
                    r = NewRecord(true);
                }
                host.Step("Downloading and verifying the Ubuntu 24.04 image");
                string image = host.Download(Package.RootUri, Package.RootSha,
                                             Path.Combine(Cache, "ubuntu-24.04.tar.gz"));
                host.Step("Importing a private WSL 2 environment");
                var parent = Path.GetDirectoryName(Location(r));
                Host.Plain(parent);
                Directory.CreateDirectory(parent);
                using (var pin = new FileStream(image, FileMode.Open, FileAccess.Read, FileShare.Read))
                {
                    if (Host.Hash(pin) != Package.RootSha || Match(r, false) != null)
                        throw new InvalidDataException("The import inputs changed.");
                    Directory.CreateDirectory(Location(r));
                    host.Run(Wsl, new[] { "--import", r.Name, Location(r), image, "--version", "2" }, 900,
                             null, true);
                }
                r.RegistryId = Match(r, true).Id;
                r.Phase = "imported";
                Host.Save(RecordPath, r);
            }
            if (r.Phase == "imported")
            {
                host.Step("Recording the private Linux identity");
                // The importer has returned and its matching registry ID has already been recorded.
                var exists = Guest(
                    r, "root",
                    new[] { "/bin/sh", "-c",
                            "if test -e /etc/opennaoe-environment-id; then echo yes; else echo no; fi" });
                if (exists == "no")
                    using (var bytes = new MemoryStream(Encoding.ASCII.GetBytes(r.Id + "\n"))) Guest(
                        r, "root",
                        new[] { "/bin/dd", "of=/etc/opennaoe-environment-id", "conv=excl", "status=none" },
                        90, bytes);
                Identity(r);
                r.Phase = "marked";
                Host.Save(RecordPath, r);
            }
            Identity(r);
            return r;
        }
        internal static long RequiredSpace()
        {
            return (File.Exists(RecordPath) && Read().Phase == "ready" ? 4L : 8L) * 1073741824L;
        }
        internal static void VerifySpace()
        {
            long required=RequiredSpace();
            if (new DriveInfo(Path.GetPathRoot(Host.Data)).AvailableFreeSpace < required)
                throw new IOException("Setup requires " + ProjectCopy.Format(required) + " of available disk space.");
        }
        internal void Prepare(bool replacing)
        {
            CheckWindows();
            Host.Plain(Host.Data);
            Directory.CreateDirectory(Host.Data);
            Host.Plain(Cache);
            Directory.CreateDirectory(Cache);
            VerifySpace();
            var exe=Host.StableExe();
            host.Stage(2,"Checking the Windows features for WSL 2");
            PrepareWindows(exe);
            if (replacing && (!File.Exists(RecordPath) || Read().Phase == "planned"))
            {
                host.Step("Downloading and verifying Ubuntu before removing the earlier version");
                host.Download(Package.RootUri,Package.RootSha,Path.Combine(Cache,"ubuntu-24.04.tar.gz"));
            }
            VerifySpace();
        }
        internal EngineRecord Install()
        {
            host.Stage(3, "Preparing the private Ubuntu environment");
            var r = Import();
            host.Stage(4, "Transferring the verified compiled application");
            var tmp = Guest(r, "root", new[] { "/usr/bin/mktemp", "-d", "/var/tmp/hullcfd.XXXXXXXXXX" });
            if (!Regex.IsMatch(tmp, @"^/var/tmp/hullcfd\.[A-Za-z0-9]{10}$"))
                throw new IOException("The guest did not return a private staging folder.");
            try
            {
                using (var bytes = Host.Payload()) Guest(
                    r, "root", new[] { "/bin/dd", "of=" + tmp + "/app.tar.gz", "conv=excl", "status=none" },
                    120, bytes);
                string sha = Guest(r, "root", new[] { "/usr/bin/sha256sum", tmp + "/app.tar.gz" });
                if (!sha.StartsWith(Package.Archive + "  ", StringComparison.Ordinal))
                    throw new InvalidDataException("The transferred application failed verification.");
                Guest(r, "root",
                      new[] { "/bin/tar", "--extract", "--gzip", "--no-same-owner", "--file",
                              tmp + "/app.tar.gz", "--directory", tmp });
                host.Step("Installing the application and checking OpenFOAM v2412");
                Guest(r, "root",
                      new[] { tmp + "/app/hullcfd", "provision", "--environment-id", r.Id,
                              "--receipt-sha256", Package.Receipt },
                      3600, null, true);
                var ready =
                    Guest(r, "opennaoe",
                          new[] { "/usr/bin/sha256sum", "/opt/opennaoe-hullcfd/current/app/runtime.json" });
                if (!ready.StartsWith(Package.Receipt + "  ", StringComparison.Ordinal))
                    throw new IOException("The installed version did not pass its identity check.");
                r.Application = Package.Receipt;
                r.ApplicationVersion = Package.Version;
                r.Phase = "ready";
                Host.Save(RecordPath, r);
            }
            finally
            {
                try
                {
                    Guest(r, "root", new[] { "/bin/rm", "-rf", "--", tmp }, 60);
                }
                catch (Exception e)
                {
                    host.Report("Temporary files were retained. " + e.Message);
                }
            }
            ApplySettings(r);
            return r;
        }
        // WSL reads a distribution's wsl.conf when it starts. Stop only this private engine, which Setup
        // started and in which no application runs, so that from its next start systemd and interop
        // are off and the Windows drives are read-only.
        void ApplySettings(EngineRecord r)
        {
            try
            {
                if (IsRunning(host, r.Name))
                {
                    CheckRegistration(r);
                    host.Run(Wsl, new[] { "--terminate", r.Name }, 90);
                }
            }
            catch (Exception e)
            {
                host.Report("The private engine applies its saved settings when WSL next stops it. " + e.Message);
            }
        }
    }
}
