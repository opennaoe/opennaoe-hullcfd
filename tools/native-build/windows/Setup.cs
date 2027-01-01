// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Linq;
using System.Net;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

[assembly:System.Reflection.AssemblyTitle("OpenNAOE Hull Resistance CFD")]
[assembly:System.Reflection.AssemblyCompany("OpenNAOE")]
[assembly:System.Reflection.AssemblyProduct("OpenNAOE Hull Resistance CFD")]
[assembly:System.Reflection.AssemblyCopyright("Copyright 2026 OpenNAOE")]

namespace HullCFD
{
    internal static class Program
    {
        internal static string LogPath;
        static readonly object LogLock = new object();
        internal static void Log(string line)
        {
            if (String.IsNullOrEmpty(LogPath) || line.Contains("#session="))
                return;
            // The log is a diagnostic aid: a full disk or an unwritable folder must not stop Setup or an opening.
            try
            {
                lock (LogLock) File.AppendAllText(LogPath, DateTime.Now.ToString("HH:mm:ss") + "  " + line +
                                                               Environment.NewLine);
            }
            catch (IOException) { }
            catch (UnauthorizedAccessException) { }
            catch (System.Security.SecurityException) { }
            catch (NotSupportedException) { }
        }
        internal static void StartLog()
        {
            if (LogPath != null)
                return;
            Host.Plain(Host.Data);
            Directory.CreateDirectory(Host.Data);
            LogPath = Path.Combine(Host.Data, "setup-" + DateTime.Now.ToString("yyyyMMdd-HHmmss") + "-" +
                                                  Guid.NewGuid().ToString("N") + ".log");
        }
        internal static void Exclusive(Action operation)
        {
            using (var mutex = new Mutex(false, @"Local\OpenNAOE-ResistanceCFD-" + Host.Account))
            {
                bool owner = false;
                try
                {
                    try
                    {
                        owner = mutex.WaitOne(0);
                    }
                    catch (AbandonedMutexException)
                    {
                        owner = true;
                    }
                    if (!owner)
                        throw new SetupBusy();
                    operation();
                }
                finally
                {
                    if (owner)
                        mutex.ReleaseMutex();
                }
            }
        }
        // An application that is still running is closed before Setup changes anything, and only with consent.
        // "ask" receives what is running ("idle", "mesh", "solve", "unknown") and, if the application
        // then does not end, "force". Without "ask" (a non-interactive run) Setup stops, as before.
        internal static void CloseRunning(Host host, Func<string, bool> ask, string refusal)
        {
            if (!File.Exists(Engine.RecordPath))
                return;
            var record = Engine.Read();
            // also an application that is closing, or whose work is still stopping after its window and its
            // listener have gone: maintenance waits for it too
            string url = Session.Recorded(record);
            string life = Session.Life(host, record, url);
            if (life == "ended")
                return;
            // WSL answers no query, and no session was recorded since Windows started: nothing of HullCFD runs,
            // and this is the state a repair is for. Any other unconfirmed state keeps maintenance waiting.
            if (life == "unreachable" && Session.NoneSinceStart())
                return;
            if (ask == null)
                throw new IOException(refusal);
            Session.Close(host, record, url, ask);
        }
        internal static void Install(Host host, bool memory, Func<EarlierInstall, EarlierChoice> review = null,
                                     SetupKind? expected = null, Func<string, bool> close = null)
        {
            var engine = new Engine(host);
            CloseRunning(host, close, "Choose Close application in HullCFD, then reopen Setup.");
            host.Stage(1, "Checking for an earlier installation");
            using (Host.Payload())
            {
            }
            bool alongside = false;
            EarlierInstall.WithOldInstallerLock(delegate {
                var old = EarlierInstall.Inspect();
                var record = File.Exists(Engine.RecordPath) ? Engine.Read() : null;
                var state = SetupInventory.Describe(record, record == null ? null : Maintenance.InstalledVersion(record), old.Found);
                if (!state.CanInstall || (expected.HasValue && expected.Value != state.Kind))
                    throw new IOException("The installation state has changed or requires a different Setup. Reopen the installer for the installed version.");
                EarlierChoice choice = null;
                alongside = old.Found;
                if (old.Found && (record == null || record.Phase != "ready"))
                {
                    if (review == null)
                        throw new IOException("Open setup to review the earlier installation and the project-copy option.");
                    choice=review(old);
                    if (choice==null)
                        throw new OperationCanceledException("Installation cancelled. Your earlier installation and projects were kept.");
                    alongside = choice.Alongside;
                }
                StartLog();
                bool replace = choice != null && !alongside;
                engine.Prepare(replace);
                if (replace) old.Replace(host, choice.CopyPath, Engine.VerifySpace, true);
            });
            var r = engine.Install();
            host.Stage(5, "Creating the Windows shortcuts and registration");
            Maintenance.Register(r, host, alongside);
            if (memory)
                Maintenance.AdjustMemory();
            host.Stage(6, "Installation completed.");
        }
        internal static void RemoveEarlier(Host host, Func<EarlierInstall, EarlierChoice> review)
        {
            EarlierInstall.WithOldInstallerLock(delegate {
                var compiled = Engine.Read();
                if (compiled.Phase != "ready") throw new IOException("Finish the compiled installation first.");
                var engine = new Engine(host);
                engine.CheckRegistration(compiled);
                var earlier = EarlierInstall.Inspect();
                if (!earlier.Found) throw new IOException("The earlier installation could not be found.");
                var choice = review(earlier);
                if (choice == null || choice.Alongside) throw new OperationCanceledException("Removal cancelled.");
                StartLog();
                earlier.Replace(host, choice.CopyPath, delegate { engine.CheckRegistration(compiled); }, false);
                Maintenance.RestoreStandaloneShortcuts(compiled, host);
            });
        }
        // The shortcut shows only the small opening window. A failure offers Setup, which repairs and shows the log.
        static int Launch()
        {
            var window = new LaunchWindow();
            Application.Run(window);
            if (window.Failure == null)
                return 0;
            if (window.Failure is SetupBusy)
            {
                MessageBox.Show("HullCFD is already opening, or Setup is running. Its window appears when it is ready.",
                                "OpenNAOE Hull Resistance CFD", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return 1;
            }
            if (MessageBox.Show(window.Failure.Message + Environment.NewLine + Environment.NewLine +
                                "Open Setup to repair HullCFD or to show the log?", "OpenNAOE Hull Resistance CFD",
                                MessageBoxButtons.YesNo, MessageBoxIcon.Error) == DialogResult.Yes)
                Application.Run(new SetupWindow(""));
            return 1;
        }
        [System.Runtime.InteropServices.DllImport("user32.dll")]
        static extern bool SetProcessDPIAware();
        [STAThread]
        static int Main(string[] args)
        {
            ServicePointManager.SecurityProtocol = SecurityProtocolType.Tls12;
            // Before anything asks for the display's scale: the windows are drawn sharp and sized by it.
            try { SetProcessDPIAware(); }
            catch (DllNotFoundException) { }
            catch (EntryPointNotFoundException) { }
            try
            {
                if (args.Length == 1 && args[0] == "--verify")
                {
                    using (Host.Payload())
                    {
                    }
                    return 0;
                }
                if (args.Length == 3 && args[0] == "--enable-wsl")
                    return new Engine(new Host(delegate {})).Enable(args[1], Guid.ParseExact(args[2], "N"));
                Engine.CheckWindows();
                // These two non-interactive entry points run the same installation and launch paths on a test
                // VM.
                if (args.Length == 1 && args[0] == "--install-engine")
                {
                    Exclusive(delegate { Install(new Host(Log), false); });
                    return 0;
                }
                if (args.Length == 1 && args[0] == "--serve")
                {
                    StartLog();
                    Exclusive(delegate { new Session(new Host(Log)).Open(false); });
                    return 0;
                }
                if (args.Length > 1 || (args.Length == 1 && args[0] != "--open" && args[0] != "--remove" &&
                                        args[0] != "--resume"))
                    throw new ArgumentException("Unrecognized setup option.");
                Application.EnableVisualStyles();
                Application.SetCompatibleTextRenderingDefault(false);
                if (args.Length == 1 && args[0] == "--open")
                    return Launch();
                Application.Run(new SetupWindow(args.Length == 0 ? "" : args[0]));
                return 0;
            }
            catch (Exception error)
            {
                if (args.Length != 0 && args[0] == "--enable-wsl")
                {
                    var native = error as Win32Exception;
                    return native == null ? error.HResult : native.NativeErrorCode;
                }
                if (LogPath != null)
                    Log(error.Message);
                if (args.Length == 0 ||
                    (args[0] != "--verify" && args[0] != "--install-engine" && args[0] != "--serve"))
                    MessageBox.Show(error.Message, "OpenNAOE Hull Resistance CFD", MessageBoxButtons.OK,
                                    MessageBoxIcon.Error);
                return error is WindowsRestartRequired ? 3010 : 1;
            }
        }
    }

    internal sealed class SetupBusy : IOException
    {
        internal SetupBusy() : base("Another HullCFD setup or launch is in progress.") {}
    }

    // A small window with the product mark and a running bar while the shortcut opens HullCFD.
    internal sealed class LaunchWindow : Form
    {
        internal Exception Failure;
        bool busy = true;

        internal LaunchWindow() : this(true) {}
        // start is false only for screen captures.
        internal LaunchWindow(bool start)
        {
            bool contrast = SystemInformation.HighContrast;
            Color back = contrast ? SystemColors.Window : SetupAppearance.Navy;
            Color fore = contrast ? SystemColors.WindowText : Color.White;
            Text = "Opening Hull Resistance CFD";
            Font = new Font("Segoe UI", 10);
            FormBorderStyle = FormBorderStyle.None;
            StartPosition = FormStartPosition.CenterScreen;
            ShowInTaskbar = true;
            ClientSize = new Size(470, 150);
            Padding = new Padding(1);
            BackColor = contrast ? SystemColors.WindowFrame : Color.FromArgb(72, 104, 124);
            Icon = Icon.ExtractAssociatedIcon(Host.Self);
            Color muted = contrast ? SystemColors.WindowText : Color.FromArgb(198, 212, 221);
            // Laid out by hand: the logo, at its right the name, "Opening…" and, in smaller type, the step being carried
            // out, and below them a running bar. The step wraps within its column, and the window takes the height of its
            // content, so that the step is shown whole at any scale or text size.
            var body = new Panel { Dock = DockStyle.Fill, BackColor = back, ForeColor = fore };
            var mark = new PictureBox { Name = "productLogo", Size = new Size(64, 64), SizeMode = PictureBoxSizeMode.Zoom,
                AccessibleName = "HullCFD logo" };
            using (var stream = new MemoryStream(Convert.FromBase64String(Package.BrandPng)))
            using (var image = Image.FromStream(stream))
                mark.Image = new Bitmap(image);
            mark.Disposed += delegate { mark.Image.Dispose(); };
            var product = new Label { Text = "Hull Resistance CFD", AutoSize = false };
            SetupAppearance.Style(this, product, 1.4f, FontStyle.Bold);
            var opening = new Label { Text = "Opening…", AutoSize = false, ForeColor = fore };
            var state = new Label { Name = "openingStep", Text = "Checking the installation…", AutoSize = false,
                ForeColor = muted };
            SetupAppearance.Style(this, state, 0.9f, FontStyle.Regular);
            var bar = new ProgressBar { Style = ProgressBarStyle.Marquee, MarqueeAnimationSpeed = 30, Height = 14,
                AccessibleName = "Opening Hull Resistance CFD" };
            body.Controls.AddRange(new Control[] { mark, product, opening, state, bar });
            Controls.Add(body);
            bool fitting = false;
            Action fit = delegate {
                if (fitting || IsDisposed) return;
                fitting = true;
                try
                {
                    // The logo is scaled with the window (DPI), so its size gives the scale of the spacing too.
                    float scale = mark.Width / 64f;
                    Func<int, int> at = value => (int)Math.Round(value * scale);
                    int left = at(20), top = at(16), right = at(20), bottom = at(16);
                    int x = left + mark.Width + at(16), width = Math.Max(at(120), body.ClientSize.Width - x - right);
                    int y = 0;
                    var lines = new[] { product, opening, state };
                    var heights = new int[lines.Length];
                    for (int i = 0; i < lines.Length; i++)
                    {
                        heights[i] = lines[i].GetPreferredSize(new Size(width, 0)).Height;
                        y += heights[i] + (i == 0 ? 0 : at(2));
                    }
                    int row = Math.Max(mark.Height, y);
                    mark.Location = new Point(left, top + (row - mark.Height) / 2);
                    y = top + (row - y) / 2;
                    for (int i = 0; i < lines.Length; i++)
                    {
                        if (i > 0) y += at(2);
                        lines[i].Bounds = new Rectangle(x, y, width, heights[i]);
                        y += heights[i];
                    }
                    int barTop = top + row + at(12);
                    bar.Bounds = new Rectangle(left, barTop, Math.Max(1, body.ClientSize.Width - left - right), bar.Height);
                    int change = barTop + bar.Height + bottom - body.ClientSize.Height;
                    if (change != 0)
                    {
                        ClientSize = new Size(ClientSize.Width, ClientSize.Height + change);
                        if (Visible) Top -= change / 2;   // stays centred
                    }
                }
                finally { fitting = false; }
            };
            Load += delegate { fit(); };
            Shown += delegate { fit(); };
            state.TextChanged += delegate { fit(); };
            foreach (var line in new[] { product, opening, state }) line.FontChanged += delegate { fit(); };
            body.Resize += delegate { fit(); };
            SetupAppearance.ScaleToDisplay(this);
            // Closing the window would end the launch half-way, so it closes itself when HullCFD is open or opening fails.
            FormClosing += delegate(object sender, FormClosingEventArgs e) {
                if (busy && e.CloseReason == CloseReason.UserClosing) e.Cancel = true;
            };
            if (!start) { busy = false; return; }
            Shown += delegate {
                Task.Run(delegate {
                    Exception failure = null;
                    try
                    {
                        Program.StartLog();
                        // The window shows each step of the opening as Session reports it.
                        var host = new Host(Program.Log);
                        host.OnStep = step => {
                            try { if (!IsDisposed) BeginInvoke((Action)delegate { state.Text = step + "…"; }); }
                            catch (InvalidOperationException) { }   // the window has closed; the opening goes on
                        };
                        Program.Exclusive(delegate { new Session(host).Open(true); });
                    }
                    catch (Exception e)
                    {
                        failure = e;
                        try { Program.Log(e.Message); } catch (Exception) { }
                    }
                    // Whatever happened, the window is released: it reports the failure, or closes.
                    Action finish = delegate { Failure = failure; busy = false; Close(); };
                    try { if (!IsDisposed) BeginInvoke(finish); }
                    catch (InvalidOperationException) { Failure = failure; busy = false; }
                });
            };
        }
    }

    internal sealed class SetupWindow : Form
    {
        readonly Label title = new Label { Name = "stepHeading", AutoSize = true };
        readonly Label notice = SetupAppearance.Notice();
        readonly Label facts = new Label { Name = "installationFacts", AutoSize = true };
        readonly Label status = new Label { Name = "setupStatus", AutoSize = true };
        readonly Label timing = new Label { AutoSize = true };
        readonly LinkLabel saved = new LinkLabel { AutoSize = true };
        readonly LinkLabel help = new LinkLabel { Text = "Installation help", AutoSize = true };
        readonly Panel scroll = new Panel { AutoScroll = true, Dock = DockStyle.Fill };
        readonly ProgressBar progress = new ProgressBar { Dock = DockStyle.Fill, Height = 18, Maximum = 6 };
        readonly TextBox log = new TextBox { Multiline = true, ReadOnly = true, ScrollBars = ScrollBars.Vertical,
                                             Dock = DockStyle.Fill, TabStop = false };
        readonly Button primary = new Button(), remove = new Button { Text = "Remove" },
                        removeEarlier = new Button { Text = "Remove earlier version" },
                        cancel = new Button(), details = new Button { Text = "Show log" },
                        abortResume = new Button { Text = "Cancel setup" };
        // What the WSL setting does to other applications is a line of its own under the option: a label wraps at
        // every size and scale, where the text of a check box is cut off.
        readonly Label memoryNote = new Label { Name = "memoryNote", AutoSize = true, UseMnemonic = false,
            Text = "This applies to all WSL 2 applications on this PC after WSL restarts." };
        readonly CheckBox memory = new CheckBox { AutoSize = true }, consent = new CheckBox { AutoSize = true,
            Checked = true, Text = "I understand what Setup will install" };
        readonly CheckBox launch = new CheckBox { Name = "openOnFinish", Text = "Open HullCFD when Setup finishes",
                                                 Checked = true, AutoSize = true };
        readonly Stopwatch elapsed = new Stopwatch();
        readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer { Interval = 1000 };
        SetupInventory inventory;
        Host host;
        bool busy, restartPending, completed, showProgress, progressScrollQueued;
        string estimate = "", savedPath;
        static readonly Color Blue = Color.FromArgb(11, 83, 148), Red = Color.FromArgb(138, 28, 18),
                              Green = Color.FromArgb(30, 102, 52);

        internal SetupWindow(string mode)
        {
            Text = "OpenNAOE Hull Resistance CFD";
            Font = new Font("Segoe UI", 10);
            ClientSize = new Size(820, 805);
            Load += delegate { SetupAppearance.FitToDesktop(this); };
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = SystemColors.Window;
            Icon = Icon.ExtractAssociatedIcon(Host.Self);
            var grid = new TableLayoutPanel { Dock = DockStyle.Top, AutoSize = true, ColumnCount = 1,
                Padding = new Padding(18, 10, 18, 8) };
            grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            SetupAppearance.Style(this, title, 1.4f, FontStyle.Bold);
            SetupAppearance.Style(this, status, 1f, FontStyle.Bold);
            var plan = Maintenance.Recommended();
            memory.Visible = memory.Checked = plan != null;
            if (plan != null) memory.Text = "Use recommended WSL 2 settings (" + plan[0] + " GiB RAM, " +
                plan[1] + " GiB swap)";
            memoryNote.Visible = plan != null;
            if (mode == "--resume") ReadResumeOptions();
            var banner = SetupAppearance.Banner(this, "Setup");
            foreach (Control row in new Control[] { banner, title, notice, facts, consent, memory, memoryNote, status,
                                                     progress, timing, log, saved })
            {
                row.Margin = row == memoryNote ? new Padding(22, 0, 3, 6) : new Padding(3, 3, 3, 4);
                grid.RowStyles.Add(new RowStyle(SizeType.AutoSize));
                grid.Controls.Add(row, 0, grid.RowStyles.Count - 1);
            }
            var buttons = new FlowLayoutPanel { Name = "setupActions", AutoSize = true, Dock = DockStyle.Fill,
                Padding = new Padding(18, 5, 18, 10), WrapContents = true };
            foreach (var button in new[] { primary, remove, removeEarlier, details, abortResume, cancel })
            {
                button.AutoSize = true;
                button.AutoSizeMode = AutoSizeMode.GrowAndShrink;
                button.MinimumSize = new Size(76, 0);
                buttons.Controls.Add(button);
            }
            var options = new FlowLayoutPanel { Name = "setupFooterOptions", Dock = DockStyle.Fill,
                AutoSize = true, Padding = new Padding(18, 3, 18, 0), WrapContents = true, Margin = Padding.Empty };
            options.Controls.Add(launch);
            options.Controls.Add(help);
            var footer = new TableLayoutPanel { Dock = DockStyle.Fill, AutoSize = true, ColumnCount = 1, RowCount = 2 };
            footer.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            footer.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            footer.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            buttons.Margin = Padding.Empty;
            footer.Controls.Add(options, 0, 0);
            footer.Controls.Add(buttons, 0, 1);
            scroll.Controls.Add(grid);
            Controls.Add(SetupAppearance.WithFooter(scroll, footer));
            scroll.ClientSizeChanged += delegate {
                int width = Math.Max(SetupAppearance.Px(190), scroll.ClientSize.Width - grid.Padding.Horizontal -
                                          SystemInformation.VerticalScrollBarWidth - SetupAppearance.Px(12));
                foreach (Control label in new Control[] { title, notice, facts, consent, memory, status, timing, saved })
                    label.MaximumSize = new Size(width, 0);
                memoryNote.MaximumSize = new Size(Math.Max(SetupAppearance.Px(120), width - memoryNote.Margin.Left), 0);
                log.Height = Math.Max(SetupAppearance.Px(85),
                                      Math.Min(SetupAppearance.Px(310), scroll.ClientSize.Height / 3));
                QueueProgressView();
            };
            SetupAppearance.ScaleToDisplay(this);
            // The smallest window: the status, the progress, the first line of the log and the buttons are in view
            // at this size, which the screen checks require at every scale. FitToDesktop lowers it on a desktop
            // that cannot hold it.
            MinimumSize = SizeFromClientSize(new Size(SetupAppearance.Px(580), SetupAppearance.Px(420)));
            saved.LinkClicked += delegate {
                if (!String.IsNullOrEmpty(savedPath) && File.Exists(savedPath))
                    Process.Start(new ProcessStartInfo(Path.GetDirectoryName(savedPath)) { UseShellExecute = true });
            };
            help.LinkClicked += delegate { ShowHelp(this); };
            timer.Tick += delegate { ShowTime(); };
            FormClosed += delegate { timer.Dispose(); };
            primary.Click += delegate {
                if (restartPending) { Restart(); return; }
                if (inventory == null || !inventory.CanInstall) return;
                var kind = inventory.Kind;
                bool adjust = memory.Checked, openAfter = launch.Checked;
                string action = kind == SetupKind.Repair || kind == SetupKind.Incomplete ? "Repairing"
                              : kind == SetupKind.Update ? "Updating" : "Installing";
                BeginWork(action + " HullCFD…", delegate(Host h) {
                    Program.Install(h, adjust, old => ReviewEarlier(old, false), kind, AskToClose);
                    string result = kind == SetupKind.Update ? "Update complete." :
                                    action == "Repairing" ? "Repair complete." : "Installation complete.";
                    return OpenAfterSetup(openAfter, delegate { new Session(h).Open(true); }, Append, result);
                });
            };
            remove.Click += delegate { Removal(); };
            removeEarlier.Click += delegate {
                BeginWork("Removing the earlier HullCFD…", delegate(Host h) {
                    Program.RemoveEarlier(h, old => ReviewEarlier(old, true));
                    return "The earlier version was removed. Your compiled HullCFD installation is available.";
                });
            };
            details.Click += delegate { ShowLog(this); };
            abortResume.Click += delegate {
                if (MessageBox.Show(this, "Cancel automatic setup continuation at sign-in?", "Cancel setup",
                    MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
                try
                {
                    Engine.ClearResume(Path.Combine(Host.Data, "versions", Host.FileHash(Host.Self), "HullCFD.exe"));
                    restartPending = false;
                    SetStatus("Automatic continuation cancelled. Reopen Setup to continue.", Red);
                    RefreshControls();
                }
                catch (Exception error) { SetStatus(error.Message, Red); }
            };
            cancel.Click += delegate {
                if (!busy) { Close(); return; }
                host.Cancelled = true;
                SetStatus("Stopping after the current component finishes…", Blue);
            };
            consent.CheckedChanged += delegate { RefreshControls(); };
            status.FontChanged += delegate { RefreshControls(); };
            FormClosing += delegate(object sender, FormClosingEventArgs e) {
                if (!busy) return;
                e.Cancel = true;
                host.Cancelled = true;
                SetStatus("Stopping after the current component finishes…", Blue);
            };
            Shown += delegate {
                ReadInventory();
                SetStatus(mode == "--resume" ? "Windows has restarted. Continue Setup when ready." : "Ready.", SystemColors.WindowText);
                ShowTime();
                // The window opens at its top. In a small window the first control of the body would otherwise be
                // scrolled into view when it takes the focus, with the banner half hidden.
                if (!showProgress) scroll.AutoScrollPosition = Point.Empty;
                if (mode == "--remove" && inventory.HasEngine) Removal();
                else if (AcceptButton != null) ((Button)AcceptButton).Select();
            };
        }

        // HullCFD keeps running when its window is closed. Setup asks before it closes it, and says what stops.
        bool AskToClose(string running)
        {
            return (bool)Invoke((Func<bool>)delegate {
                string title = "OpenNAOE Hull Resistance CFD", text;
                if (running == "force")
                    text = "HullCFD has not closed after a minute.\n\nStop it now? This ends HullCFD's private Linux " +
                           "engine at once. Other WSL distributions and Windows programs are not affected. Work that " +
                           "was not saved is lost.";
                else if (running == "unsure")
                    text = "Setup cannot confirm whether HullCFD is still running: its private Linux engine did not " +
                           "answer.\n\nStop the engine now and continue? This ends HullCFD's private Linux engine at " +
                           "once. Other WSL distributions and Windows programs are not affected. Work that was not " +
                           "saved is lost.";
                else if (running == "idle")
                    text = "HullCFD is still running in the background: closing its window does not stop it.\n\n" +
                           "Close HullCFD now and continue? Saved projects, meshes and results are kept.";
                else
                    text = (running == "solve" ? "HullCFD is running a solve."
                            : running == "mesh" ? "HullCFD is building a mesh."
                            : "HullCFD is still running in the background and may be building a mesh or running a solve.") +
                           "\n\nClosing it now stops that work at once. A solve can then be continued only from its " +
                           "last complete save; a mesh build starts again. To save the solver's current time step " +
                           "first, choose No, open HullCFD and choose Close application.\n\nStop the work, close " +
                           "HullCFD and continue?";
                bool quiet = running == "idle";
                return MessageBox.Show(this, text, title, MessageBoxButtons.YesNo,
                                       quiet ? MessageBoxIcon.Question : MessageBoxIcon.Warning,
                                       quiet ? MessageBoxDefaultButton.Button1 : MessageBoxDefaultButton.Button2) ==
                       DialogResult.Yes;
            });
        }
        EarlierChoice ReviewEarlier(EarlierInstall old, bool removeOnly)
        {
            return (EarlierChoice)Invoke((Func<EarlierChoice>)delegate {
                using (var window = new EarlierWindow(old, removeOnly))
                    return window.ShowDialog(this) == DialogResult.OK ? window.Choice : null;
            });
        }

        void SetStatus(string message, Color color)
        {
            status.Text = message;
            status.ForeColor = SystemInformation.HighContrast ? SystemColors.WindowText : color;
        }

        void ReadInventory()
        {
            try { inventory = SetupInventory.Read(); }
            catch (Exception error) { inventory = new SetupInventory { Kind = SetupKind.Unknown, Problem = error.Message }; }
            ApplyInventory(inventory);
            try { RefreshCopy(); }
            catch (IOException error) { saved.Visible = false; Program.Log(error.Message); }
            catch (UnauthorizedAccessException error) { saved.Visible = false; Program.Log(error.Message); }
        }

        void ApplyInventory(SetupInventory state)
        {
            inventory = state;
            string relation;
            switch (state.Kind)
            {
                case SetupKind.Fresh:
                    title.Text = "Install Hull Resistance CFD";
                    notice.Text = "Setup will install HullCFD for this Windows user in a private Ubuntu environment.";
                    relation = "Setup version " + Package.Version + ".";
                    break;
                case SetupKind.Earlier:
                    title.Text = "An earlier Hull Resistance CFD installation was found";
                    notice.Text = "Choose whether to replace the earlier version or install this version alongside it. Keeping both gives each version its own projects and shortcut.";
                    relation = "This Setup holds the newer compiled version " + Package.Version + ".";
                    break;
                case SetupKind.Repair:
                case SetupKind.Update:
                    bool update = state.Kind == SetupKind.Update;
                    title.Text = update ? "Update or remove Hull Resistance CFD" : "Repair or remove Hull Resistance CFD";
                    notice.Text = "HullCFD " + state.Version + " is installed for this user. " +
                        (update ? "Update installs " + Package.Version + " and keeps your projects." : "Repair restores its files and keeps your projects.") +
                        " Remove lets you choose what to uninstall.";
                    relation = update ? "This Setup holds the newer version " + Package.Version + "." : "This Setup holds the same version.";
                    break;
                case SetupKind.Incomplete:
                    title.Text = "Complete the Hull Resistance CFD installation";
                    notice.Text = "Setup found a partially installed engine. Repair checks its identity and continues the installation.";
                    relation = "Setup version " + Package.Version + ".";
                    break;
                case SetupKind.Newer:
                    title.Text = "A newer Hull Resistance CFD version is installed";
                    notice.Text = "Use the newer installer to repair or remove HullCFD " + state.Version + ".";
                    relation = "This Setup holds the older version " + Package.Version + ".";
                    break;
                default:
                    title.Text = "Check the Hull Resistance CFD installation";
                    notice.Text = state.Problem ?? "Setup could not verify the installed version. Open the installer that installed it.";
                    relation = "Setup version " + Package.Version + ".";
                    break;
            }
            if (state.HasEarlier && state.HasEngine)
                notice.Text += " An earlier installation is also present and can be removed separately.";
            facts.Text = relation;
            if (!String.IsNullOrEmpty(state.Distribution))
                facts.Text += Environment.NewLine + "Projects in " + state.Distribution + ": " + Engine.Workspace;
            if (state.CanInstall)
            {
                bool ready = state.Kind == SetupKind.Repair || state.Kind == SetupKind.Update;
                facts.Text += Environment.NewLine + (ready
                    ? "Downloads only missing installation components."
                    : "First download: about 370 MiB for Ubuntu 24.04, plus OpenFOAM v2412, its dependencies and WSL if needed.");
                string space = (ready ? "4" : "8") + " GiB required";
                try { space += ", " + ProjectCopy.Format(new DriveInfo(Path.GetPathRoot(Host.Data)).AvailableFreeSpace) + " available"; }
                catch (IOException) { }
                facts.Text += Environment.NewLine + "Installation space: " + space + ".";
            }
            RefreshControls();
        }

        void RefreshControls()
        {
            if (inventory == null) return;
            bool idle = !busy && !completed && !restartPending;
            primary.Text = restartPending ? "Restart Windows…" :
                inventory.Kind == SetupKind.Update ? "Update" : inventory.Kind == SetupKind.Earlier ? "Choose how to install…" :
                inventory.HasEngine ? "Repair" : "Install";
            primary.Visible = restartPending || (idle && inventory.CanInstall);
            primary.Enabled = restartPending || consent.Checked;
            remove.Visible = idle && inventory.HasEngine;
            removeEarlier.Visible = idle && inventory.HasEarlier &&
                                    (inventory.Kind == SetupKind.Update || inventory.Kind == SetupKind.Repair);
            abortResume.Visible = restartPending;
            cancel.Text = busy ? "Cancel" : restartPending ? "Restart later" : "Close";
            bool showOptions = inventory.CanInstall && !completed;
            launch.Visible = showOptions;
            consent.Visible = showOptions && idle;
            memory.Visible = memoryNote.Visible = showOptions && idle && !String.IsNullOrEmpty(memory.Text);
            consent.Enabled = memory.Enabled = launch.Enabled = idle;
            foreach (var button in new[] { primary, remove, removeEarlier, details, abortResume, cancel })
                SetupAppearance.ActionStyle(button, button == primary || (button == cancel && completed), status.Font);
            AcceptButton = completed ? cancel : idle && primary.Visible && primary.Enabled ? primary : null;
        }

        void QueueProgressView()
        {
            if (!showProgress || progressScrollQueued || IsDisposed || !IsHandleCreated) return;
            progressScrollQueued = true;
            BeginInvoke((Action)delegate {
                progressScrollQueued = false;
                if (IsDisposed || !scroll.VerticalScroll.Visible || scroll.ClientSize.Height < 1) return;
                int top = scroll.PointToClient(status.PointToScreen(Point.Empty)).Y;
                int logLines = Math.Min(log.Height, 2 * log.Font.Height + 8);
                int bottom = scroll.PointToClient(log.PointToScreen(new Point(0, logLines))).Y;
                int shift = top < 0 ? top : Math.Max(0, Math.Min(top, bottom - scroll.ClientSize.Height + 4));
                if (shift != 0)
                    scroll.AutoScrollPosition = new Point(0, Math.Max(0, -scroll.AutoScrollPosition.Y + shift));
            });
        }

        void ShowTime()
        {
            timing.Text = "Elapsed  " + elapsed.Elapsed.ToString(@"hh\:mm\:ss") + (String.IsNullOrEmpty(estimate) ? "" : "     " + estimate);
        }

        internal static void ShowHelp(IWin32Window owner)
        {
            MessageBox.Show(owner, "First installation needs internet access and 8 GiB of free space. Windows may request administrator approval or a restart. After a restart sign in to the same account and continue Setup." +
                    Environment.NewLine + Environment.NewLine + "An earlier source-based installation can be kept alongside this version or replaced. Replacement offers a verified copy of its projects. When both are installed, use HullCFD (compiled) for this version." +
                    Environment.NewLine + Environment.NewLine + "Close the running HullCFD application before repair or removal. Use Show log for setup problems, or Save diagnostics in the application for a mesh or solve problem.",
                    "HullCFD installation help", MessageBoxButtons.OK, MessageBoxIcon.Information);
        }

        internal static void ShowLog(IWin32Window owner)
        {
            try
            {
                var latest = !Directory.Exists(Host.Data) ? null : new DirectoryInfo(Host.Data)
                    .EnumerateFiles("setup-*.log").Where(file => file.Length > 0).OrderByDescending(file => file.LastWriteTimeUtc).FirstOrDefault();
                if (latest == null) { MessageBox.Show(owner, "Setup creates a log when an operation begins.", "Setup log"); return; }
                Host.Plain(latest.FullName);
                Process.Start(new ProcessStartInfo(Path.Combine(Host.Sys, "notepad.exe"), Host.Quote(latest.FullName)) { UseShellExecute = false });
            }
            catch (Exception error) { MessageBox.Show(owner, error.Message, "Setup log"); }
        }

        void Restart()
        {
            if (MessageBox.Show(this, "Save your work before restarting Windows. Restart now and continue Setup at your next sign-in?",
                "Restart Windows", MessageBoxButtons.YesNo, MessageBoxIcon.Question, MessageBoxDefaultButton.Button2) != DialogResult.Yes) return;
            try { new Host(Append).Run(Path.Combine(Host.Sys, "shutdown.exe"), new[] { "/r", "/t", "0" }, 30); }
            catch (Exception error) { SetStatus(error.Message, Red); }
        }

        sealed class ResumeOptions
        {
            public ResumeOptions() {}
            public string Installer { get; set; }
            public bool Open { get; set; }
            public bool Memory { get; set; }
        }
        static string OptionsPath { get { return Path.Combine(Host.Data, "resume-options.json"); } }

        void ReadResumeOptions()
        {
            try
            {
                if (!File.Exists(OptionsPath)) return;
                var selection = Host.Read<ResumeOptions>(OptionsPath);
                if (selection != null && selection.Installer == Host.FileHash(Host.Self))
                {
                    launch.Checked = selection.Open;
                    memory.Checked = selection.Memory;
                }
            }
            catch (Exception e) { Program.Log(e.Message); }
        }

        void RefreshCopy()
        {
            string receipt = Path.Combine(Host.Data, "earlier-project-copy.txt");
            Host.Plain(receipt);
            savedPath = File.Exists(receipt) ? File.ReadAllText(receipt) : null;
            saved.Visible = !String.IsNullOrEmpty(savedPath) && File.Exists(savedPath);
            if (saved.Visible)
                saved.Text = "Open folder of verified project copy: " + savedPath;
        }

        void Append(string message)
        {
            Program.Log(message);
            if (IsDisposed || !IsHandleCreated) return;
            try
            {
                BeginInvoke((Action)delegate {
                    if (IsDisposed) return;
                    if (log.TextLength > 16000) log.Text = log.Text.Substring(8000);
                    log.AppendText(message + Environment.NewLine);
                });
            }
            catch (InvalidOperationException) { }
        }

        void ShowWorking(string message)
        {
            busy = showProgress = true;
            completed = restartPending = false;
            SetStatus(message, Blue);
            progress.Value = 0;
            progress.Style = ProgressBarStyle.Marquee;
            progress.MarqueeAnimationSpeed = 35;
            estimate = "";
            elapsed.Restart();
            timer.Start();
            RefreshControls();
            QueueProgressView();
        }

        internal static string OpenAfterSetup(bool selected, Action open, Action<string> report, string result)
        {
            if (selected)
            {
                try { open(); }
                catch (Exception error)
                {
                    report("HullCFD could not open automatically. " + error.Message);
                    return result + " Open HullCFD from its shortcut.";
                }
            }
            return result;
        }

        void ShowStage(int stage)
        {
            progress.Style = ProgressBarStyle.Blocks;
            progress.Value = Math.Max(0, Math.Min(progress.Maximum, stage));
        }

        void BeginWork(string message, Func<Host, string> action)
        {
            if (busy) return;
            host = new Host(Append);
            host.OnStage = stage => BeginInvoke((Action)delegate { ShowStage(stage); });
            host.OnEstimate = value => BeginInvoke((Action)delegate { estimate = value; });
            ShowWorking(message);
            Task.Run(delegate {
                string result = null, error = null;
                bool restart = false;
                try { Program.Exclusive(delegate { result = action(host); }); }
                catch (Exception e) { error = e.Message; restart = e is WindowsRestartRequired; Append(error); }
                if (!IsDisposed) BeginInvoke((Action)delegate { FinishWork(result, error, restart); });
            });
        }

        void FinishWork(string result, string error, bool restart)
        {
            elapsed.Stop();
            timer.Stop();
            estimate = "";
            ShowTime();
            busy = false;
            showProgress = true;
            restartPending = restart;
            completed = error == null && !restart;
            progress.MarqueeAnimationSpeed = 0;
            progress.Style = ProgressBarStyle.Blocks;
            if (completed) progress.Value = progress.Maximum;
            ReadInventory();
            if (restart)
            {
                try { Host.Save(OptionsPath, new ResumeOptions { Installer = Host.FileHash(Host.Self),
                                                                Open = launch.Checked, Memory = memory.Checked }); }
                catch (Exception e) { Append(e.Message); }
            }
            SetStatus(restart ? "Restart Windows to continue Setup." : completed ? result + " Choose Close to finish." : "Setup stopped. " + error,
                      restart ? Blue : completed ? Green : Red);
            if (completed)
            {
                title.Text = "Hull Resistance CFD setup complete";
                notice.Text = "Setup has finished. You can view the setup log or close this window.";
                facts.Visible = false;
                cancel.Select();
            }
            QueueProgressView();
        }

        // The question before this version is removed. It is built for 100% and scaled to the display as the
        // other windows are; the screen checks build it at every scale.
        internal static Form RemovalDialog()
        {
            // 500 wide at 100%: at 200% it still fits a desktop 1024 px wide. The two choices have room for two
            // lines, so that their text is never cut off.
            var form = new Form { Text = "Remove Hull Resistance CFD", Font = new Font("Segoe UI", 10),
                                  StartPosition = FormStartPosition.CenterParent,
                                  ClientSize = new Size(500, 210), MinimizeBox = false,
                                  MaximizeBox = false, FormBorderStyle = FormBorderStyle.FixedDialog };
            var keep = new RadioButton {
                Name = "keepEngine",
                Text = "Remove Windows shortcuts and registration. Keep projects and engine.",
                AutoSize = false, Checked = true, Left = 16, Top = 14, Width = 468, Height = 42
            };
            var full = new RadioButton {
                Name = "removeEngine",
                Text = "Remove the private Linux engine and its projects from this computer.",
                AutoSize = false, Left = 16, Top = 60, Width = 468, Height = 42
            };
            var back = new CheckBox { Name = "exportBackup", Text = "Export a backup before removing the engine",
                                      Checked = true,
                                      Enabled = false,
                                      AutoSize = false,
                                      Left = 37,
                                      Top = 106, Width = 447, Height = 28 };
            full.CheckedChanged += delegate
            {
                back.Enabled = full.Checked;
            };
            var confirm = new Button { Name = "removalContinue", Text = "Continue", Left = 288, Top = 158, Width = 96, Height = 34,
                                       DialogResult = DialogResult.OK };
            var stop = new Button { Name = "removalCancel", Text = "Cancel", Left = 392, Top = 158, Width = 92, Height = 34,
                                    DialogResult = DialogResult.Cancel };
            form.Controls.AddRange(new Control[] { keep, full, back, confirm, stop });
            form.CancelButton = stop;
            SetupAppearance.ScaleToDisplay(form);
            return form;
        }

        void Removal()
        {
            if (busy || !File.Exists(Engine.RecordPath))
                return;
            if (Maintenance.InInstalledDirectory())
            {
                Maintenance.OpenRemovalCopy();
                Close();
                return;
            }
            using (var form = RemovalDialog())
            {
                var full = (RadioButton)form.Controls["removeEngine"];
                var back = (CheckBox)form.Controls["exportBackup"];
                if (form.ShowDialog(this) != DialogResult.OK)
                    return;
                string backup = null;
                bool erase = full.Checked;
                if (erase && back.Checked)
                    using (var dialog = new SaveFileDialog { Filter = "WSL backup (*.tar)|*.tar",
                                                             FileName = "HullCFD-backup.tar" })
                    {
                        if (dialog.ShowDialog(this) != DialogResult.OK)
                            return;
                        backup = dialog.FileName;
                    }
                if (erase && MessageBox.Show(
                                 this, "Remove the verified private HullCFD engine and all projects in it?",
                                 "Confirm engine removal", MessageBoxButtons.YesNo, MessageBoxIcon.Warning,
                                 MessageBoxDefaultButton.Button2) != DialogResult.Yes)
                    return;
                BeginWork("Removing HullCFD…", h =>
                          {
                              Program.StartLog();
                              Maintenance.Remove(h, erase, backup, AskToClose);
                              return erase ? "HullCFD was removed." : "Windows shortcuts and registration were removed. Your projects and engine were kept.";
                          });
            }
        }
    }
}
