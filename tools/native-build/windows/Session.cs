// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Net;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace HullCFD
{
    internal sealed class SessionRecord
    {
        public string Id { get; set; }
        public string Release { get; set; }
        public string Url { get; set; }
    }
    internal sealed class Session
    {
        internal static readonly string PathName = Path.Combine(Host.Data, "session.json");
        static readonly Regex Address =
            new Regex(@"^http://127\.0\.0\.1:([0-9]{1,5})/#session=([A-Za-z0-9_-]{32,128})$");
        readonly Host host;
        readonly Engine engine;
        internal Session(Host host)
        {
            this.host = host;
            engine = new Engine(host);
        }

        internal static Dictionary<string, object> Request(string url, string endpoint, object body = null)
        {
            var match = Address.Match(url ?? "");
            if (!match.Success || Int32.Parse(match.Groups[1].Value) > 65535 ||
                Int32.Parse(match.Groups[1].Value) < 1)
                throw new InvalidDataException("The application returned an invalid local address.");
            var origin = "http://127.0.0.1:" + match.Groups[1].Value;
            var req = (HttpWebRequest)WebRequest.Create(origin + "/api/v1/" + endpoint);
            req.Proxy = null;
            req.AllowAutoRedirect = false;
            req.Timeout = 2500;
            req.ReadWriteTimeout = 2500;
            req.Headers["Authorization"] = "Bearer " + match.Groups[2].Value;
            if (body != null)
            {
                req.Method = "POST";
                req.ContentType = "application/json";
                req.Headers["Origin"] = origin;
                var data = Encoding.UTF8.GetBytes(new JavaScriptSerializer().Serialize(body));
                req.ContentLength = data.Length;
                using (var s = req.GetRequestStream()) s.Write(data, 0, data.Length);
            }
            using (var response = (HttpWebResponse)req.GetResponse()) using (
                var reader = new StreamReader(response.GetResponseStream()))
            {
                if (response.StatusCode != HttpStatusCode.OK || response.ContentLength < 1 ||
                    response.ContentLength > 4096 || response.ContentType.Split(new[] { ';' })[0] != "application/json")
                    throw new IOException("Unexpected application response.");
                return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
            }
        }
        static bool Ready(string url)
        {
            try
            {
                var reply = Request(url, "health");
                return (string)reply["schema"] == "shipcfd.health/1" && (bool)reply["closing"] == false;
            }
            catch (WebException)
            {
                return false;
            }
            catch (IOException)
            {
                return false;
            }
        }
        internal static string Active(EngineRecord r)
        {
            if (!File.Exists(PathName))
                return null;
            var saved = Host.Read<SessionRecord>(PathName);
            return saved.Id == r.Id && saved.Release == r.Application && Ready(saved.Url) ? saved.Url : null;
        }
        // Does the application still answer at all, also while it is closing?
        static bool Answers(string url)
        {
            try
            {
                Request(url, "health");
                return true;
            }
            catch (WebException)
            {
                return false;
            }
            catch (IOException)
            {
                return false;
            }
        }
        // "idle", "mesh" or "solve"; "unknown" for a version that does not report it (1.0.17 and earlier).
        internal static string Work(string url)
        {
            try
            {
                var reply = Request(url, "activity");
                var work = reply.ContainsKey("work") ? reply["work"] as string : null;
                return (string)reply["schema"] == "shipcfd.activity/1" &&
                       (work == "idle" || work == "mesh" || work == "solve") ? work : "unknown";
            }
            catch (Exception)
            {
                return "unknown";
            }
        }
        // The session Setup recorded for this installation, whether or not it still answers.
        internal static string Recorded(EngineRecord r)
        {
            try
            {
                if (!File.Exists(PathName))
                    return null;
                var saved = Host.Read<SessionRecord>(PathName);
                return saved.Release == r.Application && saved.Id == r.Id && Address.IsMatch(saved.Url ?? "")
                    ? saved.Url : null;
            }
            catch (Exception)
            {
                return null;
            }
        }
        // Is the application, or work it started, still there? The listener closes before the worker has stopped
        // and the queue is cleaned up, so a refused connection alone does not show that HullCFD has ended: the
        // private engine must also hold no service, solver or mesher process. The answer is
        //   "running"      the application answers, or the engine holds such a process;
        //   "ended"        confirmed: the engine is not registered, WSL returned its list of running distributions
        //                  without it, or its processes were scanned and none is HullCFD's;
        //   "unknown"      the engine could not be inspected (a query or the scan failed or timed out);
        //   "unreachable"  WSL answers neither the running list nor the plain list: the state a repair is for.
        // A failed inspection is never read as "ended". "wsl --list --running --quiet" prints nothing and
        // returns 0 when no distribution is running (microsoft/WSL, src/windows/common/WslClient.cpp,
        // ListDistributionsHelper), so an error from it is a failure, not a stopped engine.
        internal static string Life(string name, Func<bool> answers, Func<bool> registered, Func<string> running,
                                    Func<string> all, Func<string> scan)
        {
            try
            {
                if (answers())
                    return "running";
                if (!registered())
                    return "ended";
                bool listed;
                try
                {
                    listed = Engine.Listed(running(), name);
                }
                catch (Exception error)
                {
                    if (!(error is CommandExitException || error is System.ComponentModel.Win32Exception))
                        throw;
                    try
                    {
                        all();
                        return "unknown";
                    }
                    catch (CommandExitException)
                    {
                        return "unreachable";
                    }
                    catch (System.ComponentModel.Win32Exception)
                    {
                        return "unreachable";
                    }
                }
                if (!listed)
                    return "ended";
                string found = scan().Trim();
                return found == "alive" ? "running" : found == "ended" ? "ended" : "unknown";
            }
            catch (Exception error)
            {
                if (error is IOException || error is TimeoutException || error is InvalidDataException ||
                    error is WebException || error is System.ComponentModel.Win32Exception ||
                    error is UnauthorizedAccessException || error is System.Security.SecurityException)
                    return "unknown";
                throw;
            }
        }
        // The scan of the engine's processes: "alive", "ended" or "failed", one word. It first proves its two tools
        // on a line that must match and one that must not, so that a missing or failing tool is "failed" and never
        // "ended". A process that exits while it is being read is passed over; one that is still there but cannot
        // be read is "failed". The patterns are written so that this script does not match itself.
        internal const string Scan =
            "p='--enable-native-executio[n]|interFoa[m]|snappyHexMes[h]|mpiru[n]'; " +
            "t() { /usr/bin/tr '\\0' ' ' | /usr/bin/grep -Eq -- \"$p\"; }; " +
            "printf 'x\\0interFoa%s\\0-parallel\\0' m | t; [ $? -eq 0 ] || { echo failed; exit 0; }; " +
            "printf 'x\\0y\\0' | t; [ $? -eq 1 ] || { echo failed; exit 0; }; " +
            "n=0; for f in /proc/[0-9]*/cmdline; do " +
            "c=$(/usr/bin/tr '\\0' ' ' <\"$f\" 2>/dev/null) || " +
            "{ if [ -e \"$f\" ]; then echo failed; exit 0; fi; continue; }; " +
            "n=$((n+1)); printf '%s' \"$c\" | /usr/bin/grep -Eq -- \"$p\"; r=$?; " +
            "if [ $r -eq 0 ]; then echo alive; exit 0; fi; " +
            "if [ $r -ne 1 ]; then echo failed; exit 0; fi; " +
            "done; if [ $n -gt 0 ]; then echo ended; else echo failed; fi";
        internal static string Life(Host host, EngineRecord r, string url)
        {
            return Life(
                r.Name,
                delegate { return url != null && Answers(url); },
                delegate { return Engine.Registrations().Any(x => Engine.Same(x.Id, r.RegistryId) || Engine.Same(x.Name, r.Name)); },
                delegate { return host.Run(Engine.Wsl, new[] { "--list", "--running", "--quiet" }, 45); },
                delegate { return host.Run(Engine.Wsl, new[] { "--list", "--quiet" }, 45); },
                // only for an engine that is running: asking one that is not would start it
                delegate { return new Engine(host).Guest(r, "opennaoe", new[] { "/bin/sh", "-c", Scan }, 45); });
        }
        // Was no session recorded since Windows started? A session's record is written when it opens and removed
        // when its launcher ends, so one written before Windows started belongs to a session that the restart ended.
        internal static bool BeforeStart(DateTime written, DateTime now, ulong uptimeMilliseconds)
        {
            return written < now.AddMilliseconds(-(double)uptimeMilliseconds).AddMinutes(-2);
        }
        [System.Runtime.InteropServices.DllImport("kernel32.dll")]
        static extern ulong GetTickCount64();
        internal static bool NoneSinceStart()
        {
            try
            {
                return !File.Exists(PathName) ||
                       BeforeStart(File.GetLastWriteTimeUtc(PathName), DateTime.UtcNow, GetTickCount64());
            }
            catch (Exception)
            {
                return false;
            }
        }
        // The service's close request. "idleOnly" asks it to close only if no work is running or queued, and
        // tells whether it did. The service answers that request, or gives it up, within a second: it does not wait
        // longer for its queue ("busy"). A request that still went unanswered is therefore not left open: Setup
        // reads its outcome from the application before it asks anything else. Closing or gone, it was accepted;
        // still open after six seconds, it was refused.
        static bool Settled(string url)
        {
            for (int i = 0; i < 6; i++)
            {
                Thread.Sleep(1000);
                if (!Ready(url))
                    return true;
            }
            return false;
        }
        static bool SendClose(string url, bool idleOnly)
        {
            try
            {
                var body = new Dictionary<string, object>();
                if (idleOnly)
                    body["only_if_idle"] = true;
                var reply = Request(url, "close", body);
                return !idleOnly || (reply.ContainsKey("closing") && reply["closing"] is bool && (bool)reply["closing"]);
            }
            catch (WebException)
            {
                return !idleOnly || Settled(url);
            }
            catch (IOException)
            {
                return !idleOnly || Settled(url);
            }
        }
        // Setup closes a running application only with consent. The order of questions and actions, apart
        // from how each is carried out, so that it can be checked without Windows:
        //   work()    "idle", "mesh", "solve" or "unknown" for an application that answers; "closing" for one that
        //             is already closing or no longer answers while its processes remain.
        //   ask(x)    the user's answer to the question for x; "force" is the second question.
        //   close(b)  the application's own close request; with b, only if it is still idle, and whether it did.
        //   life()    "running", "ended", or "unknown"/"unreachable" when that could not be established.
        // Consent to close an idle application covers an idle application only: if work began while the question
        // was open, the service refuses and Setup asks again, naming the work. After a close request Setup waits
        // for the processes, not for the port. Only a confirmed end lets maintenance continue: if the processes
        // remain after "patience" pauses, or their state stays unknown for five checks, Setup asks before stopping
        // the engine ("force", or "unsure" when it does not know), and after stopping it the end must be confirmed.
        internal static void CloseFlow(Func<string> work, Func<string, bool> ask, Func<bool, bool> close,
                                       Func<string> life, Action stop, Action<string> step, Action pause,
                                       int patience)
        {
            string state = work();
            if (state != "closing")
            {
                if (!ask(state))
                    throw new OperationCanceledException("Nothing was changed. HullCFD is still running.");
                if (state == "idle" && !close(true))
                {
                    state = work();
                    if (state == "idle")
                        state = "unknown";
                    if (state != "closing")
                    {
                        if (!ask(state))
                            throw new OperationCanceledException("Nothing was changed. HullCFD is still running.");
                        close(false);
                    }
                }
                else if (state != "idle")
                    close(false);
            }
            step("Closing HullCFD");
            string now = life();
            int unsure = now == "running" || now == "ended" ? 0 : 1;
            for (int i = 0; i < patience && now != "ended" && unsure < 5; i++)
            {
                pause();
                now = life();
                unsure = now == "running" || now == "ended" ? 0 : unsure + 1;
            }
            if (now == "ended")
                return;
            if (!ask(now == "running" ? "force" : "unsure"))
                throw new OperationCanceledException(
                    now == "running"
                        ? "HullCFD has not closed yet. Reopen Setup when it has, or restart Windows first."
                        : "Setup could not confirm that HullCFD has closed, and changed nothing. Restart Windows, " +
                          "then reopen Setup.");
            step("Stopping HullCFD's private engine");
            stop();
            now = life();
            for (int i = 0; i < patience / 2 && now != "ended"; i++)
            {
                pause();
                now = life();
            }
            if (now != "ended")
                throw new IOException(
                    now == "running"
                        ? "HullCFD could not be stopped. Restart Windows, then reopen Setup."
                        : "Setup could not confirm that HullCFD has stopped, and changed nothing. Restart Windows, " +
                          "then reopen Setup.");
        }
        internal static void Close(Host host, EngineRecord r, string url, Func<string, bool> ask)
        {
            CloseFlow(
                delegate { return url != null && Ready(url) ? Work(url) : "closing"; },
                ask,
                delegate(bool idleOnly) { return SendClose(url, idleOnly); },
                delegate { return Life(host, r, url); },
                delegate {
                    new Engine(host).CheckRegistration(r);
                    try
                    {
                        host.Run(Engine.Wsl, new[] { "--terminate", r.Name }, 90);
                    }
                    catch (CommandExitException)
                    {
                        throw new IOException("HullCFD's private engine could not be stopped, and Setup changed " +
                                              "nothing. Restart Windows, then reopen Setup.");
                    }
                },
                host.Step,
                delegate { Thread.Sleep(1000); },
                60);
            // only now is the record of that session cleared
            try
            {
                if (url != null && File.Exists(PathName) && Host.Read<SessionRecord>(PathName).Url == url)
                    File.Delete(PathName);
            }
            catch (IOException)
            {
            }
            host.Report("HullCFD was closed.");
        }
        static void OpenBrowser(string url)
        {
            foreach (var root in new[] { Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86),
                                         Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles) })
            {
                var edge = Path.Combine(root, "Microsoft", "Edge", "Application", "msedge.exe");
                if (File.Exists(edge))
                {
                    Process
                        .Start(new ProcessStartInfo(edge,
                                                    Host.Quote("--app=" + url)) { UseShellExecute = false })
                        .Dispose();
                    return;
                }
            }
            if (MessageBox.Show("Microsoft Edge was unavailable. Open HullCFD in your default browser?",
                                "OpenNAOE Hull Resistance CFD", MessageBoxButtons.YesNo,
                                MessageBoxIcon.Question) != DialogResult.Yes)
                return;
            Process.Start(new ProcessStartInfo(url) { UseShellExecute = true }).Dispose();
        }
        static string SafeFolder(string relative, EngineRecord r)
        {
            if (relative == null || relative.Length > 3072)
                throw new InvalidDataException("Invalid folder name.");
            foreach (var part in relative.Length == 0 ? new string[0] : relative.Split(new[] { '/' }))
            {
                if (part.Length == 0 || part.Length > 255 || part.EndsWith(".") || part.EndsWith(" ") ||
                    part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0 ||
                    Regex.IsMatch(part, @"^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)",
                                  RegexOptions.IgnoreCase))
                    throw new InvalidDataException("Invalid folder name.");
            }
            return @"\\wsl$\" + r.Name + Engine.Workspace.Replace('/', '\\') +
                   (relative.Length == 0 ? "" : "\\" + relative.Replace('/', '\\'));
        }
        void Folder(string url, string line, EngineRecord r)
        {
            const string prefix = "OPENNAOE_OPEN_FOLDER=";
            try
            {
                if (line.Length > 8192)
                    return;
                var data = new JavaScriptSerializer().Deserialize<Dictionary<string, string>>(
                    line.Substring(prefix.Length));
                if (data.Count != 2 || !Regex.IsMatch(data["request_id"], "^[a-f0-9]{32}$"))
                    return;
                string target = SafeFolder(data["relative_path"], r);
                var answer = Request(url, "folder-open-claim", data);
                if ((string)answer["request_id"] != data["request_id"] || !(bool)answer["allowed"])
                    return;
                string status = "failed";
                try
                {
                    engine.CheckRegistration(r);
                    var explorer = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.Windows),
                                                "explorer.exe");
                    Process
                        .Start(new ProcessStartInfo(explorer, Host.Quote(target)) { UseShellExecute = false })
                        .Dispose();
                    status = "requested";
                }
                finally
                {
                    Request(url, "folder-open-receipt",
                            new { request_id = data["request_id"], status = status });
                }
            }
            catch (Exception)
            {
                host.Report("File Explorer could not confirm a folder request.");
            }
        }
        int reviewingMemory;
        void ReviewMemory(string url, string token)
        {
            if (Interlocked.Exchange(ref reviewingMemory, 1) != 0) return;
            ThreadPool.QueueUserWorkItem(delegate {
                try
                {
                    int[] plan = Maintenance.Recommended();
                    if (plan == null) return;
                    string text = "HullCFD recommends at least " + plan[0] + " GiB RAM and " + plan[1] +
                        " GiB swap for WSL 2 on this PC. This changes the shared allowance for every WSL 2 " +
                        "distribution. Higher existing limits are retained. Windows must restart for a " +
                        "changed allowance to take effect. Apply these settings?";
                    if (MessageBox.Show(text, "HullCFD memory settings", MessageBoxButtons.YesNo,
                                        MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
                    bool changed = Maintenance.AdjustMemory();
                    if (changed) Request(url, "wsl-memory-applied", new { token = token });
                    MessageBox.Show(changed ? "Settings saved. Save other WSL work, then restart Windows. " +
                                    "Open HullCFD and start the case again." : "The configured limits already meet the recommendation.",
                                    "HullCFD memory settings");
                }
                catch (Exception ex) { MessageBox.Show(ex.Message, "HullCFD memory settings"); }
                finally { Interlocked.Exchange(ref reviewingMemory, 0); }
            });
        }

        internal void Open(bool browser)
        {
            Engine.CheckWindows();
            var r = Engine.Read();
            engine.CheckRegistration(r);
            if (r.Phase != "ready" || r.Application != Package.Receipt)
                throw new IOException("Install this version before opening it.");
            string existing = Active(r);
            if (existing != null)
            {
                if (browser)
                    OpenBrowser(existing);
                return;
            }
            host.Step("Starting the private Ubuntu engine");
            engine.Identity(r);
            host.Step("Checking the engine settings and version");
            string policy = engine.Guest(r, "opennaoe", new[] { Engine.Installed, "isolation", "--check" });
            const string prefix = "OPENNAOE_ISOLATION_RESULT=";
            if (!policy.StartsWith(prefix, StringComparison.Ordinal) ||
                !(bool)new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(
                    policy.Substring(prefix.Length))["configured"])
                throw new IOException("The private Linux settings require repair.");
            string sha = engine.Guest(
                r, "opennaoe",
                new[] { "/usr/bin/sha256sum", "/opt/opennaoe-hullcfd/current/app/runtime.json" });
            if (!sha.StartsWith(Package.Receipt + "  ", StringComparison.Ordinal))
                throw new IOException("The installed version requires repair.");
            var env = new List<string> {
                "--distribution",
                r.Name,
                "--user",
                "opennaoe",
                "--cd",
                "/home/opennaoe",
                "--exec",
                "/usr/bin/env",
                "SHIPCFD_FOLDER_BRIDGE=stdout-v1",
                "PATH=/opt/opennaoe-hullcfd/current/python/bin:/usr/local/bin:/usr/bin:/bin"
            };
            string memoryReview = Guid.NewGuid().ToString("N");
            env.Add("SHIPCFD_WSL_MEMORY_REVIEW=" + memoryReview);
            string resources = Maintenance.Resources();
            if (resources != null)
                env.Add("SHIPCFD_HOST_RESOURCES_B64=" + resources);
            env.AddRange(new[] { "/bin/bash", "--noprofile", "--norc", "-c",
                                 "load_foam() { source /usr/lib/openfoam/openfoam2412/etc/bashrc; }; " +
                                 "load_foam >/dev/null && exec \"$0\" \"$@\"",
                                 Engine.Installed, "gui", "--enable-native-execution", "--no-browser",
                                 "--workspace", Engine.Workspace });
            var process = new Process { StartInfo = Host.ProcessInfo(Engine.Wsl, env.ToArray()) };
            string address = null;
            var gotUrl = new ManualResetEvent(false);
            process.OutputDataReceived += delegate(object sender, DataReceivedEventArgs e)
            {
                if (e.Data == null)
                    return;
                if (Address.IsMatch(e.Data))
                {
                    address = e.Data;
                    gotUrl.Set();
                }
                else if (address != null && e.Data == "OPENNAOE_REVIEW_MEMORY=" + memoryReview)
                    ReviewMemory(address, memoryReview);
                else if (address != null &&
                         e.Data.StartsWith("OPENNAOE_OPEN_FOLDER=", StringComparison.Ordinal))
                    Folder(address, e.Data, r);
            };
            process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
            {
                if (!String.IsNullOrEmpty(e.Data) && !e.Data.Contains("#session="))
                    host.Report(e.Data);
            };
            host.Step("Loading OpenFOAM and starting HullCFD");
            process.Start();
            process.StandardInput.Close();
            process.BeginOutputReadLine();
            process.BeginErrorReadLine();
            var until = Stopwatch.StartNew();
            while (!gotUrl.WaitOne(250) && !process.HasExited && until.Elapsed.TotalSeconds < 75)
            {
            }
            if (address != null)
                host.Step("Waiting for HullCFD to answer");
            while (address != null && !Ready(address) && !process.HasExited &&
                   until.Elapsed.TotalSeconds < 90)
                Thread.Sleep(200);
            if (address == null || !Ready(address))
                throw new IOException("The installed application did not answer its startup check. Open " +
                                      "the setup log for details.");
            Host.Save(PathName, new SessionRecord { Id = r.Id, Release = r.Application, Url = address });
            if (browser)
            {
                host.Step("Opening the HullCFD window");
                OpenBrowser(address);
            }
            host.Report("HullCFD is open.");
            // Keep reading the authenticated folder bridge after the setup window closes.
            var watcher = new Thread(delegate() {
                try
                {
                    process.WaitForExit();
                    if (File.Exists(PathName) && Host.Read<SessionRecord>(PathName).Url == address)
                        File.Delete(PathName);
                }
                catch (IOException)
                {
                }
                finally
                {
                    process.Dispose();
                    gotUrl.Dispose();
                }
            });
            watcher.IsBackground = false;
            watcher.Start();
        }
    }
}
