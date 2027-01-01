// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Drawing;
using System.IO;
using System.Windows.Forms;

namespace HullCFD
{
    internal static class SetupAppearance
    {
        internal static readonly Color Navy = Color.FromArgb(17, 44, 60);

        internal static Label Notice()
        {
            return new Label { Name = "stateNotice", AutoSize = true, Dock = DockStyle.Fill,
                Padding = new Padding(10, 7, 10, 7),
                BackColor = SystemInformation.HighContrast ? SystemColors.Window : Color.FromArgb(221, 235, 247),
                ForeColor = SystemInformation.HighContrast ? SystemColors.WindowText : Color.FromArgb(12, 63, 106) };
        }

        internal static void ActionStyle(Button button, bool primary, Font bold)
        {
            bool accent = primary && button.Enabled;
            bool contrast = SystemInformation.HighContrast;
            button.FlatStyle = FlatStyle.Flat;
            button.UseVisualStyleBackColor = false;
            button.Font = accent ? bold : null;
            button.Cursor = button.Enabled ? Cursors.Hand : Cursors.Default;
            button.BackColor = accent ? (contrast ? SystemColors.Highlight : Navy)
                                      : button.Enabled ? SystemColors.Window : SystemColors.Control;
            button.ForeColor = accent ? (contrast ? SystemColors.HighlightText : Color.White)
                                      : button.Enabled ? SystemColors.WindowText : SystemColors.GrayText;
            button.FlatAppearance.BorderColor = accent ? button.BackColor : SystemColors.ControlDark;
            button.FlatAppearance.MouseOverBackColor = contrast ? button.BackColor :
                accent ? Color.FromArgb(30, 99, 131) : Color.FromArgb(222, 238, 246);
            button.FlatAppearance.MouseDownBackColor = contrast ? button.BackColor :
                accent ? Color.FromArgb(13, 70, 96) : Color.FromArgb(194, 220, 232);
        }

        internal static Control WithFooter(Control body, Control footer)
        {
            var frame = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = 2 };
            frame.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            frame.RowStyles.Add(new RowStyle(SizeType.Percent, 100));
            frame.RowStyles.Add(new RowStyle(SizeType.AutoSize));
            body.Margin = footer.Margin = Padding.Empty;
            frame.Controls.Add(body, 0, 0);
            frame.Controls.Add(footer, 0, 1);
            return frame;
        }

        // The scale of the display: 1 at 100%, 2 at 200%. Windows draws text larger at a larger scale,
        // since type is sized in points, but it does not enlarge a window that is built in code as these are: its
        // size, its logo and its spacing are given in pixels. Each window is therefore built for 100% and scaled once, by this factor, when its
        // controls are in place. The value is read once from the screen, after the process has declared itself
        // DPI-aware; the screen checks set it to draw the windows as they are at other scales.
        static float displayScale;
        internal static float DisplayScale
        {
            get
            {
                if (displayScale <= 0)
                    using (var screen = Graphics.FromHwnd(IntPtr.Zero))
                        displayScale = Math.Max(1f, Math.Min(5f, screen.DpiX / 96f));
                return displayScale;
            }
            set { displayScale = value; }
        }
        internal static int Px(int value)
        {
            return (int)Math.Round(value * DisplayScale);
        }
        internal static void ScaleToDisplay(Form form)
        {
            // Windows Forms' own scaling is off, so that a window is never scaled twice.
            form.AutoScaleMode = AutoScaleMode.None;
            float scale = DisplayScale;
            if (Math.Abs(scale - 1f) > 0.005f) form.Scale(new SizeF(scale, scale));
        }

        // No larger than the desktop of its screen, whatever the scale; its smallest size gives way too.
        internal static void FitToDesktop(Form form)
        {
            var area = Screen.FromControl(form.Owner ?? form).WorkingArea;
            int width = Math.Max(200, area.Width - Px(24)), height = Math.Max(150, area.Height - Px(24));
            form.MinimumSize = new Size(Math.Min(form.MinimumSize.Width, width),
                                        Math.Min(form.MinimumSize.Height, height));
            form.Size = new Size(Math.Min(form.Width, width), Math.Min(form.Height, height));
        }

        internal static void Style(Form form, Label label, float relativeSize, FontStyle style)
        {
            Font owned = null;
            EventHandler refresh = delegate {
                var previous = owned;
                owned = new Font(form.Font.FontFamily, form.Font.SizeInPoints * relativeSize, style);
                label.Font = owned;
                if (previous != null) previous.Dispose();
            };
            refresh(form, EventArgs.Empty);
            form.FontChanged += refresh;
            label.Disposed += delegate {
                form.FontChanged -= refresh;
                owned.Dispose();
            };
        }

        internal static Control Banner(Form form, string step)
        {
            var band = new TableLayoutPanel { Name = "productBanner", BackColor = Navy,
                ForeColor = Color.White, Dock = DockStyle.Fill, AutoSize = true,
                ColumnCount = 2, RowCount = 2, Padding = new Padding(16, 13, 16, 13) };
            band.ColumnStyles.Add(new ColumnStyle(SizeType.AutoSize));
            band.ColumnStyles.Add(new ColumnStyle(SizeType.Percent, 100));
            var mark = new PictureBox { Name = "productLogo", Size = new Size(74, 74),
                Margin = new Padding(0, 0, 16, 0), SizeMode = PictureBoxSizeMode.Zoom,
                Anchor = AnchorStyles.Left };
            using (var stream = new MemoryStream(Convert.FromBase64String(Package.BrandPng)))
            using (var image = Image.FromStream(stream))
                mark.Image = new Bitmap(image);
            mark.Disposed += delegate { mark.Image.Dispose(); };
            var product = new Label { Name = "productName", Text = "Hull Resistance CFD", AutoSize = true,
                Anchor = AnchorStyles.Left | AnchorStyles.Bottom, Margin = new Padding(0) };
            Style(form, product, 1.6f, FontStyle.Bold);
            var context = new Label { Text = "OpenNAOE HullCFD  ·  Version " + Package.Version + "  ·  " + step,
                AutoSize = true, ForeColor = Color.FromArgb(198, 212, 221), Margin = new Padding(0) };
            band.Controls.Add(mark, 0, 0);
            band.SetRowSpan(mark, 2);
            band.Controls.Add(product, 1, 0);
            band.Controls.Add(context, 1, 1);
            return band;
        }
    }
}
