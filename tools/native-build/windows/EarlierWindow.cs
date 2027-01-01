// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Drawing;
using System.IO;
using System.Threading.Tasks;
using System.Windows.Forms;

namespace HullCFD
{
internal sealed class EarlierChoice
{
    internal string CopyPath;
    internal bool Alongside;
}

internal sealed class EarlierWindow : Form
{
    internal EarlierChoice Choice;
    readonly CheckBox copy =
        new CheckBox { Text = "Save a copy of my projects first", Checked = true, AutoSize = true };
    readonly Label destination = new Label { AutoSize = true }, summary = new Label { AutoSize = true };
    readonly Button change = new Button { Text = "Change…", AutoSize = true };
    readonly Button check = new Button { Text = "Check project size", AutoSize = true };
    readonly Button proceed = new Button { AutoSize = true };
    readonly Button alongside = new Button { Text = "Install alongside it", AutoSize = true };
    readonly Button cancel = new Button { Text = "Cancel", AutoSize = true };
    readonly EarlierInstall earlier;
    readonly bool removingOnly;
    readonly Host reader = new Host(delegate {});
    ProjectCopy estimate;
    bool checking, closing;
    string folder = Environment.GetFolderPath(Environment.SpecialFolder.MyDocuments), path;
    internal EarlierWindow(EarlierInstall plan, bool removeOnly)
    {
        earlier = plan;
        removingOnly = removeOnly;
        Text = removeOnly ? "Remove earlier Hull Resistance CFD" : "Earlier Hull Resistance CFD installation";
        Font = new Font("Segoe UI", 10);
        BackColor = Color.White;
        Icon = Icon.ExtractAssociatedIcon(Host.Self);
        StartPosition = FormStartPosition.CenterParent;
        ClientSize = new Size(780, 590);
        Load += delegate { SetupAppearance.FitToDesktop(this); };
        var outer = new Panel { Name = "replacementBody", Dock = DockStyle.Fill, AutoScroll = true };
        var grid = new TableLayoutPanel { Dock = DockStyle.Top, AutoSize = true, Padding = new Padding(18, 12, 18, 4),
                                          ColumnCount = 1 };
        grid.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
        var banner = SetupAppearance.Banner(this, "Setup");
        var heading = new Label { Name = "stepHeading", Text = removeOnly ? "Remove the earlier version" : "Choose how to install Hull Resistance CFD",
                                  AutoSize = true, Dock = DockStyle.Fill };
        SetupAppearance.Style(this, heading, 1.4f, FontStyle.Bold);
        var notice = SetupAppearance.Notice();
        notice.Text = removeOnly
            ? "The compiled HullCFD installation and its projects will stay on this PC."
            : "An earlier version is installed. You can replace it or keep both versions, with separate projects and shortcuts.";
        var warning = new Label {
            AutoSize = true,
            Text = (removeOnly ? "" : "Installing alongside uses a separate Ubuntu and OpenFOAM environment. Allow 8 GiB of additional free space. Open the new version with HullCFD (compiled)." + Environment.NewLine + Environment.NewLine) +
                   "Removing the earlier version deletes its private engine, projects, cases, meshes and results, Windows files, shortcuts and registration. Choose whether to save its projects before removal."
        };
        var options = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill };
        options.Controls.Add(change);
        options.Controls.Add(check);
        var actions = new FlowLayoutPanel { Name = "replacementActions", AutoSize = true,
            Dock = DockStyle.Fill, Padding = new Padding(18, 8, 18, 12), WrapContents = true };
        proceed.Text = removeOnly ? "Remove earlier version" : "Replace the earlier version";
        alongside.Visible = !removeOnly;
        actions.Controls.Add(proceed);
        actions.Controls.Add(alongside);
        actions.Controls.Add(cancel);
        var showLocations = new LinkLabel { Name = "showLocations", Text = "Show items found on this PC", AutoSize = true,
                                           Visible = earlier.Found };
        var locations = new TextBox { Text = String.Join(Environment.NewLine, earlier.RemovalLocations()),
            AccessibleName = "Items found on this PC", ReadOnly = true, Multiline = true, WordWrap = true,
            ScrollBars = ScrollBars.Vertical, Dock = DockStyle.Fill, Height = 88, Visible = false };
        showLocations.LinkClicked += delegate {
            locations.Visible = !locations.Visible;
            showLocations.Text = locations.Visible ? "Hide items found on this PC" : "Show items found on this PC";
        };
        var links = new FlowLayoutPanel { AutoSize = true, Dock = DockStyle.Fill };
        var logLink = new LinkLabel { Name = "earlierLog", Text = "Show log", AutoSize = true };
        var helpLink = new LinkLabel { Name = "earlierHelp", Text = "Installation help", AutoSize = true };
        logLink.LinkClicked += delegate { SetupWindow.ShowLog(this); };
        helpLink.LinkClicked += delegate { SetupWindow.ShowHelp(this); };
        links.Controls.Add(logLink);
        links.Controls.Add(helpLink);
        Control[] rows = { banner, heading, notice, warning, showLocations, locations, copy, destination, options, summary, links };
        foreach (var row in rows)
        {
            row.Margin = new Padding(3, 6, 3, 6);
            grid.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            grid.Controls.Add(row, 0, grid.RowStyles.Count - 1);
        }
        outer.Controls.Add(grid);
        Controls.Add(SetupAppearance.WithFooter(outer, actions));
        outer.ClientSizeChanged += delegate
        {
            int w = Math.Max(SetupAppearance.Px(240), outer.ClientSize.Width - grid.Padding.Horizontal -
                                      SystemInformation.VerticalScrollBarWidth - SetupAppearance.Px(10));
            foreach (var item in new[] { heading, notice, warning, destination, summary })
                item.MaximumSize = new Size(w, 0);
        };
        SetupAppearance.ScaleToDisplay(this);
        // the smallest window at which the screen checks require every choice and button in view
        MinimumSize = SizeFromClientSize(new Size(SetupAppearance.Px(580), SetupAppearance.Px(420)));
        change.Click += delegate
        {
            using (var dialog = new FolderBrowserDialog {
                SelectedPath = folder, Description = "Choose a folder for the verified project ZIP."
            }) if (dialog.ShowDialog(this) == DialogResult.OK)
            {
                folder = dialog.SelectedPath;
                RefreshChoice();
            }
        };
        check.Click += async delegate
        {
            await CheckSize();
        };
        copy.CheckedChanged += delegate
        {
            RefreshChoice();
        };
        cancel.Click += delegate
        {
            Close();
        };
        alongside.Click += delegate
        {
            Choice = new EarlierChoice { Alongside = true };
            DialogResult = DialogResult.OK;
        };
        proceed.Click += delegate
        {
            RefreshChoice();
            if (!proceed.Enabled)
                return;
            Choice = new EarlierChoice { CopyPath = copy.Checked ? path : null };
            DialogResult = DialogResult.OK;
        };
        FormClosing += delegate(object sender, FormClosingEventArgs args)
        {
            if (checking)
            {
                closing = true;
                reader.Cancelled = true;
                args.Cancel = true;
            }
        };
        AcceptButton = cancel;
        CancelButton = cancel;
        RefreshChoice();
    }
    async Task CheckSize()
    {
        checking = true;
        RefreshChoice();
        try
        {
            estimate = await Task.Run(() => earlier.Estimate(reader));
        }
        catch (Exception error)
        {
            estimate = null;
            summary.Text = error.Message;
        }
        finally
        {
            checking = false;
            if (closing)
                Close();
            else
            {
                string message = summary.Text;
                RefreshChoice();
                if (estimate == null)
                    summary.Text = message;
            }
        }
    }
    void RefreshChoice()
    {
        bool save = copy.Checked;
        alongside.Enabled = !checking;
        change.Enabled = check.Enabled = save && !checking;
        copy.Enabled = !checking;
        proceed.Enabled = !checking && !save;
        if (!save)
        {
            destination.Text =
                "Removing the earlier version will also delete its projects and results without a backup.";
            summary.Text = "Choose Cancel to keep the earlier version as it is.";
            return;
        }
        try
        {
            if (String.IsNullOrEmpty(folder) || !Directory.Exists(folder))
                throw new IOException("Choose an existing destination folder.");
            path = ProjectCopy.AvailableName(folder);
            destination.Text = "Save the verified project copy to " + path;
            long free = ProjectCopy.Free(path);
            summary.Text =
                checking ? "Reading the earlier workspace. No files are being removed."
                : estimate == null
                    ? "Choose Check project size to review the copy before removal. Available: " +
                          ProjectCopy.Format(free) + "."
                    : "Projects: " + ProjectCopy.Format(estimate.Bytes) +
                          ". Space needed while copying: " + ProjectCopy.Format(estimate.Required + 1048576) +
                          ". Available: " + ProjectCopy.Format(free) + ".";
            if (!checking && estimate != null)
            {
                EarlierInstall.Destination(path, estimate.Required + 1048576, !removingOnly);
                proceed.Enabled = true;
            }
        }
        catch (Exception e)
        {
            summary.Text = e.Message;
        }
    }
}
}
