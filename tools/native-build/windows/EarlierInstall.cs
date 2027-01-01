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
using System.Threading;
using Microsoft.Win32;

namespace HullCFD
{
internal sealed class EarlierInstall
{
    internal static readonly string Root = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "OpenNAOE", "HullCFD");
    static readonly string Current = Path.Combine(Root, "Compiled");
    internal const string AppKey = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\OpenNAOE-HullCFD";
    const string RunKey = @"Software\Microsoft\Windows\CurrentVersion\RunOnce";
    static readonly string[] RunNames = { "OpenNAOEHullCFDSetup", "!OpenNAOEHullCFDSetup" };
    static readonly Regex OldName = new Regex(@"^OpenNAOE-HullCFD(?:-[0-9a-f]{32})?$");
    internal readonly List<Engine.Registration> Engines = new List<Engine.Registration>();
    readonly List<string> links = new List<string>(), runs = new List<string>();
    string appIdentity, configuredEngine, missingSource;
    readonly Dictionary<string, string> workspace = new Dictionary<string, string>();
    bool folder;
    internal bool Found
    {
        get {
            return folder || Engines.Count > 0 || links.Count > 0 || runs.Count > 0 || appIdentity != null;
        }
    }

    internal IEnumerable<string> RemovalLocations()
    {
        if (folder)
            yield return "Earlier Windows files in " + Root + " (the Compiled subfolder is kept)";
        foreach (var engine in Engines)
        {
            yield return "WSL distribution: " + engine.Name + " (" + engine.Path + ")";
            yield return "Project workspace in " + engine.Name + ": " + workspace[engine.Id];
        }
        foreach (var link in links)
            yield return "Shortcut: " + link;
        foreach (var value in runs)
            yield return "Sign-in entry: HKEY_CURRENT_USER\\" + RunKey + "\\" + value;
        if (appIdentity != null)
            yield return "Windows registration: HKEY_CURRENT_USER\\" + AppKey;
    }

    static bool Inside(string path, string parent)
    {
        return Engine.Same(path, parent) ||
               path.StartsWith(parent + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase);
    }
    static string[] Children(string path)
    {
        return Directory.Exists(path) ? Directory.GetFileSystemEntries(path) : new string[0];
    }
    static bool Reparse(string path)
    {
        return (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0;
    }
    static IEnumerable<string> Shortcuts()
    {
        string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
        string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
        string startup = Environment.GetFolderPath(Environment.SpecialFolder.Startup);
        foreach (var dir in new[] { desktop, programs,
                                    String.IsNullOrEmpty(programs) ? "" : Path.Combine(programs, "OpenNAOE") })
            if (!String.IsNullOrEmpty(dir))
                foreach (var name in new[] { "HullCFD.lnk", "OpenNAOE Hull CFD.lnk" })
                    yield return Path.Combine(dir, name);
        if (!String.IsNullOrEmpty(startup))
            yield return Path.Combine(startup, "OpenNAOE Hull CFD - Continue setup.lnk");
        if (!String.IsNullOrEmpty(programs))
            yield return Path.Combine(programs, "OpenNAOE", "Continue Hull CFD setup.lnk");
    }
    static bool OwnCommand(string command)
    {
        // Accept a whole rooted argument, never a path mentioned inside another argument.
        return Regex.Matches(command ?? "", @"(?:^|\s)(?:""([^""]+)""|([^\s""]+))(?=\s|$)")
            .Cast<Match>()
            .Select(m => m.Groups[1].Success ? m.Groups[1].Value : m.Groups[2].Value)
            .Any(value =>
                 {
                     if (!Path.IsPathRooted(value))
                         return false;
                     try
                     {
                         string p = Path.GetFullPath(value);
                         return Inside(p, Root) && !Inside(p, Current);
                     }
                     catch (ArgumentException)
                     {
                         return false;
                     }
                     catch (NotSupportedException)
                     {
                         return false;
                     }
                 });
    }
    static bool OwnLink(string file)
    {
        if (!File.Exists(file) || Reparse(file))
            return false;
        Host.Plain(file);
        object shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true)), link = null;
        try
        {
            link = Maintenance.Com(shell, "CreateShortcut", BindingFlags.InvokeMethod, file);
            string target = (string)Maintenance.Com(link, "TargetPath", BindingFlags.GetProperty);
            string args = (string)Maintenance.Com(link, "Arguments", BindingFlags.GetProperty);
            if (OwnCommand(Host.Quote(target)))
                return true;
            string ps = Path.Combine(Host.Sys, @"WindowsPowerShell\v1.0\powershell.exe");
            return Engine.Same(target, ps) && OwnCommand(args);
        }
        finally
        {
            if (link != null)
                Marshal.FinalReleaseComObject(link);
            Marshal.FinalReleaseComObject(shell);
        }
    }
    static string Value(IDictionary<string, object> data, string key)
    {
        object value;
        return data != null && data.TryGetValue(key, out value) ? value as string : null;
    }
    static string RegistryOwner()
    {
        using (var key = Registry.CurrentUser.OpenSubKey(AppKey))
        {
            if (key == null)
                return null;
            string raw = key.GetValue("OpenNAOERegistration") as string;
            if (String.IsNullOrEmpty(raw))
                return null;
            var owner =
                new System.Web.Script.Serialization.JavaScriptSerializer().Deserialize<Dictionary<string, object>>(
                    raw);
            if (Value(owner, "schema") != "shipcfd.windows-registration/1" ||
                !Engine.Same(Value(owner, "install_root"), Root) ||
                !Regex.IsMatch(Value(owner, "id") ?? "", "^[0-9a-f]{32}$") || key.GetSubKeyNames().Length != 0)
                return null;
            string receipt = Path.Combine(Root, "windows-registration.json");
            if (File.Exists(receipt))
            {
                var saved = Host.Read<Dictionary<string, object>>(receipt);
                if (Value(saved, "id") != Value(owner, "id") || !Engine.Same(Value(saved, "install_root"), Root))
                    throw new IOException("The earlier Windows registration and its receipt disagree.");
            }
            return raw;
        }
    }
    internal static EarlierInstall Inspect()
    {
        var plan = new EarlierInstall();
        Host.Plain(Root);
        if (File.Exists(Root))
            throw new IOException("The earlier installation path is occupied by a file.");
        plan.folder = Directory.Exists(Root) &&
                      (!Directory.Exists(Current) || Children(Root).Any(p => !Engine.Same(p, Current)));
        var all = Engine.Registrations();
        foreach (var item in all.Where(r => Inside(r.Path, Root) && !Inside(r.Path, Current)))
        {
            string expected = Path.Combine(Root, "runtimes", item.Name);
            if (!OldName.IsMatch(item.Name) || !Engine.Same(item.Path, expected) || item.Version != 2 ||
                all.Count(r => Engine.Same(r.Name, item.Name) || Engine.Overlaps(r.Path, item.Path)) != 1)
                throw new IOException("A Linux registration overlaps the earlier installation and its ownership " +
                                      "could not be verified: " +
                                      item.Name);
            Host.Plain(expected);
            plan.Engines.Add(item);
            plan.workspace.Add(item.Id, Engine.Workspace);
        }
        string config = Path.Combine(Root, "windows-installation.json");
        if (File.Exists(config))
        {
            var record = Host.Read<Dictionary<string, object>>(config);
            string name = Value(record, "distribution"), path = Value(record, "workspace");
            // Never follow an old installation record into a personal or differently registered distribution.
            var engine = plan.Engines.FirstOrDefault(r => r.Name == name);
            if (engine == null || String.IsNullOrEmpty(path))
                plan.missingSource = "The earlier installation record has no accessible project workspace. " +
                                     "Setup cannot verify a backup.";
            else
            {
                plan.configuredEngine = engine.Id;
                if (!path.StartsWith("/home/opennaoe/", StringComparison.Ordinal) ||
                    path.Split('/').Skip(1).Any(p => p.Length == 0 || p == "." || p == ".." ||
                                                     p.Any(Char.IsControl)))
                    throw new IOException("The earlier project's workspace path could not be verified.");
                plan.workspace[engine.Id] = path;
            }
            if (engine == null && all.Any(r => Engine.Same(r.Name, name)))
                throw new IOException("The earlier installation record points to another Linux environment. Its " +
                                      "files have been preserved.");
        }
        foreach (var link in Shortcuts())
            if (OwnLink(link))
                plan.links.Add(link);
        using (var key = Registry.CurrentUser.OpenSubKey(
                   RunKey)) if (key !=
                                null) foreach (var name in RunNames) if (OwnCommand(key.GetValue(name) as string))
            plan.runs.Add(name);
        plan.appIdentity = RegistryOwner();
        return plan;
    }
    string Identity()
    {
        return String.Join("\n", Engines.Select(r => r.Id + "|" + r.Name + "|" + r.Path + "|" + workspace[r.Id])
                                     .Concat(links)
                                     .Concat(runs)
                                     .Concat(new[] { appIdentity ?? "", configuredEngine ?? "",
                                                     missingSource ?? "", folder.ToString() })
                                     .OrderBy(x => x, StringComparer.Ordinal));
    }
    void Check()
    {
        if (Inspect().Identity() != Identity())
            throw new IOException("The earlier installation changed. Reopen setup and review it again.");
    }
    static void CheckEngine(Engine.Registration item)
    {
        Host.Plain(item.Path);
        var all = Engine.Registrations();
        var hits = all.Where(r => Engine.Same(r.Id, item.Id) || Engine.Same(r.Name, item.Name) ||
                                  Engine.Overlaps(r.Path, item.Path))
                       .ToList();
        if (hits.Count != 1 || hits[0].Id != item.Id || hits[0].Name != item.Name || hits[0].Version != 2 ||
            !Engine.Same(hits[0].Path, item.Path))
            throw new IOException("The earlier Linux registration changed. Its disk was preserved.");
    }
    ProcessStartInfo Guest(Engine.Registration r, string cwd, params string[] args)
    {
        CheckEngine(r);
        return Host.ProcessInfo(Engine.Wsl, new[] { "--distribution", r.Name, "--user", "root", "--cd", cwd,
                                                    "--exec", "/usr/bin/env", "LC_ALL=C" }
                                                .Concat(args)
                                                .ToArray());
    }
    static void Stop(Host host, Engine.Registration r)
    {
        CheckEngine(r);
        if (Engine.IsRunning(host, r.Name))
            host.Run(Engine.Wsl, new[] { "--terminate", r.Name }, 90);
    }
    bool HasWorkspace(Host host, Engine.Registration r)
    {
        string path = workspace[r.Id];
        var start = Guest(r, "/", "/bin/sh", "-c",
                          "if test -d \"$1\"; then readlink -e -- \"$1\"; elif test -e \"$1\" || test -L " +
                          "\"$1\"; then exit 1; else echo absent; fi",
                          "workspace", path);
        string response;
        using (var buffer = new MemoryStream())
        {
            ProjectCopy.StreamCommand(host, start, s => s.CopyTo(buffer), 90);
            response = Encoding.UTF8.GetString(buffer.ToArray()).TrimEnd('\r', '\n');
        }
        if (response == path)
            return true;
        if (response == "absent" && r.Id != configuredEngine)
            return false;
        if (response == "absent")
            throw new IOException(
                "The recorded earlier workspace is missing. Setup cannot verify a project copy.");
        throw new IOException("The earlier workspace is linked to a different location.");
    }
    string Prefix(Engine.Registration r)
    {
        return Engines.Count == 1 ? "workspace" : r.Name + "/workspace";
    }
    static IEnumerable<string> CheckDisks(string folder)
    {
        foreach (var path in Children(folder))
        {
            if (Engine.Same(path, Current) || Reparse(path))
                continue;
            if (Directory.Exists(path))
            {
                foreach (var disk in CheckDisks(path))
                    yield return disk;
            }
            else if (path.EndsWith(".vhdx", StringComparison.OrdinalIgnoreCase) ||
                     path.EndsWith(".vhd", StringComparison.OrdinalIgnoreCase))
                yield return path;
        }
    }
    ProjectCopy Inventory(Host host, bool digests)
    {
        if (missingSource != null)
            throw new IOException(missingSource);
        var copy = new ProjectCopy();
        if (CheckDisks(Root).Any(p => !Engines.Any(r => Engine.Same(Path.GetDirectoryName(p), r.Path))))
            throw new IOException("An earlier Linux disk is unregistered. Setup cannot verify a project copy " +
                                  "from it. The disk will be kept.");
        foreach (var r in Engines)
        {
            if (!HasWorkspace(host, r))
                continue;
            ProjectCopy.StreamCommand(
                host, Guest(r, workspace[r.Id], "/usr/bin/find", ".", "-printf", @"%y\0%p\0%s\0%l\0%m\0"),
                s => copy.Inventory(Prefix(r), s), 3600);
            if (digests)
                ProjectCopy.StreamCommand(host,
                                          Guest(r, workspace[r.Id], "/usr/bin/find", ".", "-type", "f", "-exec",
                                                "/usr/bin/sha256sum", "--zero", "--", "{}", "+"),
                                          s => copy.Digests(Prefix(r), s), 14400);
        }
        return copy;
    }
    internal ProjectCopy Estimate(Host host)
    {
        Check();
        // A read-only inspection can wake a previously stopped WSL distribution.
        var sleeping = Engines.Where(r => !Engine.IsRunning(host, r.Name)).ToList();
        try
        {
            return Inventory(host, false);
        }
        finally
        {
            foreach (var r in sleeping)
                Stop(host, r);
        }
    }
    internal static void Destination(string path, long bytes, bool installFollows)
    {
        var full = Path.GetFullPath(path);
        Host.Plain(full);
        string directory = ProjectCopy.FinalDirectory(Path.GetDirectoryName(full));
        if (ProjectCopy.IsGuestShare(directory) ||
            (Directory.Exists(Root) && Inside(directory, ProjectCopy.FinalDirectory(Root))) ||
            (Directory.Exists(Host.Data) && Inside(directory, ProjectCopy.FinalDirectory(Host.Data))))
            throw new IOException("Choose a Windows project-copy folder outside the HullCFD installations.");
        if (File.Exists(full) || Directory.Exists(full))
            throw new IOException("Choose a new ZIP name. The existing copy was kept.");
        if (installFollows)
        {
            string installRoot = Directory.Exists(Host.Data) ? Host.Data : Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            if (Engine.Same(ProjectCopy.Volume(installRoot), ProjectCopy.Volume(directory)))
                bytes = checked(bytes + Engine.RequiredSpace());
        }
        if (ProjectCopy.Free(full) < bytes)
            throw new IOException(
                "There is insufficient free space for the verified project copy and its temporary files.");
    }
    void Backup(Host host, string target, bool installFollows)
    {
        var before = Inventory(host, false);
        Destination(target, before.Required + 1048576, installFollows);
        string tmp = Path.Combine(Path.GetDirectoryName(target), ".HullCFD-copy-" + Guid.NewGuid().ToString("N"));
        Host.Plain(tmp);
        Directory.CreateDirectory(tmp);
        string zip = Path.Combine(tmp, "projects.zip");
        try
        {
            before.Write(host, zip, archive =>
            {
                foreach (var r in Engines)
                {
                    string prefix = Prefix(r);
                    if (!before.Entries.ContainsKey(prefix + "/"))
                        continue;
                    // Each record is a NUL-terminated UTF-8 path and size followed by that many bytes.
                    // find passes filenames as arguments. No filename is evaluated as shell text.
                    const string copyFiles =
                        @"set -eu; for f do test -f ""$f"" && test ! -L ""$f"" || exit 1; n=$(stat -c %s -- " +
                        @"""$f""); printf '%s\0%s\0' ""$f"" ""$n""; cat -- ""$f""; done";
                    ProjectCopy.StreamCommand(host,
                                              Guest(r, workspace[r.Id], "/usr/bin/find", ".", "-type", "f",
                                                    "-exec", "/bin/sh", "-c", copyFiles, "workspace", "{}", "+"),
                                              stream => before.AddFiles(host, prefix, stream, archive), 14400);
                }
            });
            var source = Inventory(host, true);
            source.Verify(host, zip);
            if (!before.Entries.Keys.SequenceEqual(source.Entries.Keys) || before.Bytes != source.Bytes)
                throw new IOException(
                    "The earlier workspace changed while it was copied. Try again after closing it.");
            host.Step("The project ZIP passed verification against the earlier workspace.");
            File.Move(zip, target);
        }
        finally
        {
            if (File.Exists(zip))
                File.Delete(zip);
            if (Directory.Exists(tmp))
                Directory.Delete(tmp);
        }
    }
    static void DeleteEntry(string p)
    {
        var attr = File.GetAttributes(p);
        if ((attr & FileAttributes.Directory) != 0)
        {
            if ((attr & FileAttributes.ReparsePoint) == 0)
                foreach (var child in Children(p))
                    DeleteEntry(child);
            Directory.Delete(p);
        }
        else
        {
            if ((attr & FileAttributes.ReadOnly) != 0 && (attr & FileAttributes.ReparsePoint) == 0)
                File.SetAttributes(p, attr & ~FileAttributes.ReadOnly);
            File.Delete(p);
        }
    }
    internal void Replace(Host host, string target, Action confirmReady, bool installFollows)
    {
        Check();
        host.Step("Stopping the earlier HullCFD engine before removal");
        foreach (var r in Engines)
            Stop(host, r);
        if (target == null)
        {
            confirmReady();
            RemoveVerified(host);
            return;
        }
        host.Step("Saving and verifying the earlier projects");
        Backup(host, target, installFollows);
        // Keep the published ZIP readable but deny replacement and deletion throughout removal.
        using (var retained = new FileStream(target, FileMode.Open, FileAccess.Read, FileShare.Read))
        {
            Host.Atomic(Path.Combine(Host.Data, "earlier-project-copy.txt"), target);
            host.Report("Verified project copy: " + target);
            confirmReady();
            RemoveVerified(host);
        }
    }
    void RemoveVerified(Host host)
    {
        host.Step("Removing the earlier installation");
        Check();
        // Past this boundary finish the approved removal, even if cancellation is requested.
        foreach (var r in Engines)
        {
            Stop(host, r);
            CheckEngine(r);
            host.Run(Engine.Wsl, new[] { "--unregister", r.Name }, 900);
            if (Engine.Registrations().Any(v => Engine.Same(v.Id, r.Id) || Engine.Same(v.Name, r.Name) ||
                                                Engine.Overlaps(v.Path, r.Path)))
                throw new IOException("WSL has not confirmed removal of the earlier engine.");
        }
        foreach (var link in links)
            if (OwnLink(link))
                File.Delete(link);
        using (var key = Registry.CurrentUser.OpenSubKey(
                   RunKey,
                   true)) if (key != null) foreach (var name in runs) if (OwnCommand(key.GetValue(name) as string))
            key.DeleteValue(name, false);
        if (appIdentity != null && RegistryOwner() == appIdentity)
            Registry.CurrentUser.DeleteSubKey(AppKey, false);
        Host.Plain(Root);
        if (Engine.Registrations().Any(r => Inside(r.Path, Root) && !Inside(r.Path, Current)))
            throw new IOException("A Linux registration still uses the earlier data folder.");
        foreach (var p in Children(Root))
            if (!Engine.Same(p, Current))
                DeleteEntry(p);
        if (Directory.Exists(Root) && Children(Root).Length == 0)
            Directory.Delete(Root);
        if (Inspect().Found)
            throw new IOException("Setup could not confirm complete removal of the earlier installation.");
    }
    internal static void WithOldInstallerLock(Action action)
    {
        string digest;
        using (var bytes = new MemoryStream(Encoding.UTF8.GetBytes(Root.ToLowerInvariant()))) digest =
            Host.Hash(bytes).Substring(0, 20).ToUpperInvariant();
        var held = new List<Mutex>();
        try
        {
            foreach (var name in new[] { "OpenNAOEHullCFDSetup-" + Host.Account,
                                         "OpenNAOEHullCFDLaunch-" + Host.Account,
                                         "OpenNAOEHullCFD-Worker-" + digest,
                                         "OpenNAOEHullCFD-WindowsSupport-" + digest })
            {
                var gate = new Mutex(false, @"Local\" + name);
                try
                {
                    if (!gate.WaitOne(0))
                    {
                        gate.Dispose();
                        throw new IOException("Close the earlier HullCFD setup or launcher and try again.");
                    }
                }
                catch (AbandonedMutexException)
                {
                }
                held.Add(gate);
            }
            action();
        }
        finally
        {
            foreach (var gate in held)
            {
                gate.ReleaseMutex();
                gate.Dispose();
            }
        }
    }
}
}
