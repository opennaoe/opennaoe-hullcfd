// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.IO;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Web.Script.Serialization;
using Microsoft.Win32;

namespace HullCFD
{
    internal sealed class CommandExitException : IOException
    {
        internal CommandExitException(string message) : base(message) {}
    }

    internal sealed class Host
    {
        internal static readonly string Data =
            Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "OpenNAOE",
                         "ResistanceCFD");
        internal static readonly string Self = Assembly.GetExecutingAssembly().Location;
        internal static readonly string Sys = Environment.GetFolderPath(Environment.SpecialFolder.System);
        internal static string Account
        {
            get {
                return WindowsIdentity.GetCurrent().User.Value;
            }
        }
        internal readonly Action<string> Report;
        internal volatile bool Cancelled;
        internal Action<int> OnStage = delegate {};
        internal Action<string> OnEstimate = delegate {};
        // The step being carried out, for a window that shows it.
        internal Action<string> OnStep = delegate {};
        internal void Stage(int stage, string message)
        {
            OnStage(stage);
            OnEstimate("");
            Step(message);
        }
        internal Host(Action<string> report)
        {
            Report = report;
        }

        internal void Step(string message)
        {
            if (Cancelled)
                throw new OperationCanceledException(
                    "Setup stopped at a component boundary. Reopen setup to continue.");
            Report(message);
            OnStep(message);
        }
        internal static string Quote(string arg)
        {
            // Match CommandLineToArgvW, including a trailing backslash before the closing quote.
            return "\"" +
                   Regex.Replace(arg, "(\\\\*)(\"|$)",
                                 m => new string('\\', m.Groups[1].Length * 2) +
                                      (m.Groups[2].Length == 0 ? "" : "\\\"")) +
                   "\"";
        }
        internal static ProcessStartInfo ProcessInfo(string program, params string[] args)
        {
            return new ProcessStartInfo(program, CommandLine(args)) {
                UseShellExecute = false,      CreateNoWindow = true,        RedirectStandardOutput = true,
                RedirectStandardError = true, RedirectStandardInput = true, WorkingDirectory = Sys
            };
        }
        internal static string CommandLine(string[] args)
        {
            // Windows Installer parses switches itself. Keep /i, /qn and logging flags bare.
            return String.Join(" ", Array.ConvertAll(args, arg =>
                arg.Length > 0 && !Regex.IsMatch(arg, @"[\s""]") ? arg : Quote(arg)));
        }
        internal string Run(string program, string[] args, int seconds, Stream input = null,
                            bool progress = false)
        {
            using (Process process = new Process())
            {
                process.StartInfo = ProcessInfo(program, args);
                var output = new StringBuilder();
                var errors = new StringBuilder();
                bool responseTooLarge = false;
                object gate = new object();
                DataReceivedEventHandler append = delegate(object sender, DataReceivedEventArgs e)
                {
                    if (e.Data == null)
                        return;
                    string line = e.Data.Replace("\0", "").Trim();
                    if (progress && line.Length > 2048)
                        line = line.Substring(0, 2048);
                    lock (gate)
                    {
                        if (progress && output.Length > 32000)
                            output.Remove(0, 16000);
                        if (!progress && (long)output.Length + line.Length > 1048576)
                            responseTooLarge = true;
                        else if (!responseTooLarge)
                            output.AppendLine(line);
                    }
                    if (progress && line.Length != 0)
                        Report(line);
                };
                process.OutputDataReceived += append;
                process.ErrorDataReceived += delegate(object sender, DataReceivedEventArgs e)
                {
                    if (e.Data == null)
                        return;
                    string line = e.Data.Replace("\0", "").Trim();
                    lock (gate)
                    {
                        if (errors.Length > 6000)
                            errors.Remove(0, 3000);
                        errors.AppendLine(line.Length > 2048 ? line.Substring(0, 2048) : line);
                    }
                    if (progress && line.Length != 0)
                        Report(line);
                };
                process.Start();
                process.BeginOutputReadLine();
                process.BeginErrorReadLine();
                try
                {
                    if (input != null)
                        input.CopyTo(process.StandardInput.BaseStream);
                }
                finally
                {
                    process.StandardInput.BaseStream.Close();
                }
                if (!process.WaitForExit(seconds * 1000))
                {
                    // A servicing process can still be completing a transaction. Never kill WSL or dpkg.
                    throw new TimeoutException(Path.GetFileName(program) +
                                               (" has not reported completion. Wait for the operation to " +
                                                "finish, then reopen setup."));
                }
                process.WaitForExit();
                if (process.ExitCode != 0)
                    throw new CommandExitException(Path.GetFileName(program) + " returned " + process.ExitCode +
                                                   ". " + errors + " " + output);
                if (responseTooLarge)
                    throw new InvalidDataException(Path.GetFileName(program) + " exceeded the response size limit.");
                return output.ToString().Trim();
            }
        }
        internal static string Hash(Stream data)
        {
            using (var sha = SHA256.Create()) return BitConverter.ToString(sha.ComputeHash(data))
                .Replace("-", "")
                .ToLowerInvariant();
        }
        internal static string FileHash(string path)
        {
            using (var data = File.OpenRead(path)) return Hash(data);
        }
        internal static Stream Payload()
        {
            var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("HullCFD.Runtime");
            if (stream == null)
                throw new InvalidDataException("The installer is missing its application.");
            if (Hash(stream) != Package.Archive)
            {
                stream.Dispose();
                throw new InvalidDataException("The embedded application failed verification.");
            }
            stream.Position = 0;
            return stream;
        }
        internal static void Plain(string name)
        {
            for (string path = Path.GetFullPath(name); path != null; path = Path.GetDirectoryName(path))
            {
                try
                {
                    if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                        throw new IOException("A linked setup location requires attention. " + path);
                }
                catch (FileNotFoundException)
                {
                }
                catch (DirectoryNotFoundException)
                {
                }
            }
        }
        internal static void Atomic(string path, string data)
        {
            Plain(path);
            var temp = path + "." + Guid.NewGuid().ToString("N");
            try
            {
                File.WriteAllText(temp, data, new UTF8Encoding(false));
                if (File.Exists(path))
                    File.Replace(temp, path, null);
                else
                    File.Move(temp, path);
            }
            finally
            {
                if (File.Exists(temp))
                    File.Delete(temp);
            }
        }
        internal static T Read<T>(string path)
        {
            Plain(path);
            if (new FileInfo(path).Length > 65536)
                throw new InvalidDataException("The installation record is too large.");
            return new JavaScriptSerializer().Deserialize<T>(File.ReadAllText(path));
        }
        internal static void Save(string path, object value)
        {
            Atomic(path, new JavaScriptSerializer().Serialize(value));
        }
        internal string Download(string uri, string expected, string file)
        {
            Plain(file);
            if (File.Exists(file) && FileHash(file) == expected)
                return file;
            string temporary = file + "." + Guid.NewGuid().ToString("N");
            try
            {
                var request = (HttpWebRequest)WebRequest.Create(uri);
                request.Timeout = 90000;
                request.ReadWriteTimeout = 60000;
                using (var response = (HttpWebResponse)request.GetResponse()) using (
                    var source =
                        response.GetResponseStream()) using (var dest =
                                                                 new FileStream(temporary, FileMode.CreateNew,
                                                                                FileAccess.Write,
                                                                                FileShare.None))
                {
                    if (response.ResponseUri.Scheme != Uri.UriSchemeHttps)
                        throw new IOException("The download requires HTTPS.");
                    long total = 0, next = 8 * 1024 * 1024;
                    var elapsed = Stopwatch.StartNew();
                    byte[] buffer = new byte[131072];
                    int n;
                    while ((n = source.Read(buffer, 0, buffer.Length)) > 0)
                    {
                        if (Cancelled)
                            throw new OperationCanceledException(
                                "Download cancelled. Reopen setup to retry.");
                        dest.Write(buffer, 0, n);
                        total += n;
                        if (total >= next)
                        {
                            Report("Downloaded " + total / 1048576 + " MiB");
                            next = total + 8 * 1048576;
                            if (response.ContentLength > total && elapsed.Elapsed.TotalSeconds > 0)
                            {
                                var left = TimeSpan.FromSeconds((response.ContentLength - total) *
                                                                elapsed.Elapsed.TotalSeconds / total);
                                OnEstimate("Estimated download time remaining: " + left.ToString(@"hh\:mm\:ss"));
                            }
                        }
                    }
                }
                if (FileHash(temporary) != expected)
                    throw new InvalidDataException("The download failed its SHA-256 check.");
                if (File.Exists(file))
                    File.Replace(temporary, file, null);
                else
                    File.Move(temporary, file);
                return file;
            }
            finally
            {
                if (File.Exists(temporary))
                    File.Delete(temporary);
            }
        }
        internal static string StableExe()
        {
            string path = Path.Combine(Data, "versions", FileHash(Self), "HullCFD.exe");
            Plain(path);
            Directory.CreateDirectory(Path.GetDirectoryName(path));
            if (!File.Exists(path))
            {
                string tmp = path + "." + Guid.NewGuid().ToString("N");
                try
                {
                    File.Copy(Self, tmp);
                    if (FileHash(tmp) != FileHash(Self))
                        throw new IOException("The setup copy failed verification.");
                    File.Move(tmp, path);
                }
                finally
                {
                    if (File.Exists(tmp))
                        File.Delete(tmp);
                }
            }
            if (FileHash(path) != FileHash(Self))
                throw new IOException("The saved installer has changed.");
            return path;
        }
    }
}
