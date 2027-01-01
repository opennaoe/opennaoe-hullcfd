// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.IO.Compression;
using System.Globalization;
using System.Linq;
using System.Text;
using Microsoft.Win32.SafeHandles;
using System.Runtime.InteropServices;
using System.Threading.Tasks;

namespace HullCFD
{
// Read the Linux tree without following its links. The independent inventory is
// compared with what a Windows ZIP reader actually extracts, including empty directories.
internal sealed class ProjectCopy
{
    internal sealed class Entry
    {
        internal string Name, Digest, LinkTarget;
        internal char Kind;
        internal long Size;
        internal int Mode;
    }
    internal readonly SortedDictionary<string, Entry> Entries =
        new SortedDictionary<string, Entry>(StringComparer.Ordinal);
    internal long Bytes, Required;
    static readonly UTF8Encoding Utf8 = new UTF8Encoding(false, true);

    internal static void StreamCommand(Host host, ProcessStartInfo start, Action<Stream> consume, int seconds)
    {
        using (var process = new Process { StartInfo = start })
        {
            process.Start();
            process.StandardInput.Close();
            var errors = process.StandardError.ReadToEndAsync();
            var reader = Task.Run(() => consume(process.StandardOutput.BaseStream));
            var clock = Stopwatch.StartNew();
            try
            {
                while (!reader.IsCompleted || !process.WaitForExit(0))
                {
                    if (reader.IsFaulted)
                        reader.GetAwaiter().GetResult();
                    if (host.Cancelled)
                        throw new OperationCanceledException("Project copy cancelled.");
                    if (clock.Elapsed.TotalSeconds > seconds)
                        throw new TimeoutException("Reading the earlier projects timed out.");
                    System.Threading.Thread.Sleep(100);
                }
                reader.GetAwaiter().GetResult();
                var message = errors.GetAwaiter().GetResult().Trim();
                if (process.ExitCode != 0)
                    throw new IOException("Reading the earlier projects failed. " + message);
            }
            finally
            {
                if (!process.HasExited)
                {
                    process.Kill();
                    process.WaitForExit();
                }
                try
                {
                    reader.GetAwaiter().GetResult();
                }
                catch
                { /* The original failure is reported. */
                }
            }
        }
    }
    static IEnumerable<string> Fields(Stream input)
    {
        using (var reader = new StreamReader(input, Utf8, false, 65536, true))
        {
            var field = new StringBuilder();
            var buffer = new char[32768];
            int count;
            while ((count = reader.Read(buffer, 0, buffer.Length)) != 0)
                for (int i = 0; i < count; i++)
                {
                    if (buffer[i] == 0)
                    {
                        yield return field.ToString();
                        field.Length = 0;
                    }
                    else
                        field.Append(buffer[i]);
                }
            if (field.Length != 0)
                throw new InvalidDataException("An incomplete Linux file record was returned.");
        }
    }
    static string Part(IEnumerator<string> fields)
    {
        if (!fields.MoveNext())
            throw new InvalidDataException("A project file record is incomplete.");
        return fields.Current;
    }
    static string Member(string prefix, string path)
    {
        if (path == ".")
            return prefix;
        if (!path.StartsWith("./", StringComparison.Ordinal) || path.Contains("\\") ||
            path.Substring(2).Split('/').Any(s => s.Length == 0 || s == "." || s == ".."))
            throw new InvalidDataException("The project contains a path that cannot be stored in this ZIP.");
        return prefix + "/" + path.Substring(2);
    }
    internal void Inventory(string prefix, Stream stream)
    {
        using (var fields = Fields(stream).GetEnumerator()) while (fields.MoveNext())
        {
            string kind = fields.Current, name = Member(prefix, Part(fields));
            long length = Int64.Parse(Part(fields), System.Globalization.CultureInfo.InvariantCulture);
            string target = Part(fields);
            int permissions = Convert.ToInt32(Part(fields), 8);
            if (permissions < 0 || permissions > 0xfff)
                throw new InvalidDataException("The Linux project returned an invalid file mode.");
            var entry = new Entry { Kind = kind[0], Name = name };
            if (kind == "d")
            {
                entry.Name += "/";
                entry.Mode = 0x4000 | permissions;
            }
            else if (kind == "f")
            {
                entry.Size = length;
                entry.Mode = 0x8000 | permissions;
            }
            else if (kind == "l")
            {
                entry.Mode = 0xa000 | permissions;
                entry.LinkTarget = target;
                var value = Utf8.GetBytes(target);
                entry.Size = value.Length;
                using (var data = new MemoryStream(value)) entry.Digest = Host.Hash(data);
            }
            else
                throw new InvalidDataException(
                    "A project contains a special Linux file that cannot be saved in a ZIP: " + name);
            Entries.Add(entry.Name, entry);
            checked
            {
                Bytes += entry.Size;
                Required += entry.Size + entry.Size / 50 + 1024L + 6L * Utf8.GetByteCount(entry.Name);
            }
        }
    }
    internal void Digests(string prefix, Stream stream)
    {
        foreach (var line in Fields(stream))
        {
            if (line.Length < 67 || line.Substring(64, 2) != "  ")
                throw new InvalidDataException("A project checksum is incomplete.");
            Entry entry;
            if (!Entries.TryGetValue(Member(prefix, line.Substring(66)), out entry) || entry.Kind != 'f' ||
                entry.Digest != null)
                throw new IOException("An earlier project changed during the copy.");
            entry.Digest = line.Substring(0, 64);
        }
    }
    internal void Write(Host host, string path, Action<ZipArchive> addFiles)
    {
        using (var file = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None))
        using (var archive = new ZipArchive(file, ZipArchiveMode.Create))
        {
            AddFoldersAndLinks(host, archive);
            addFiles(archive);
        }
        ProjectZip.UnixCreator(path, Entries.Count, true);
    }
    void AddFoldersAndLinks(Host host, ZipArchive archive)
    {
        foreach (var item in Entries.Values)
        {
            if (host.Cancelled)
                throw new OperationCanceledException("Project copy cancelled.");
            if (item.Kind == 'f')
                continue;
            var member = archive.CreateEntry(item.Name, CompressionLevel.NoCompression);
            if (item.Kind == 'd')
            {
                member.ExternalAttributes = (item.Mode << 16) | 0x10;
                continue;
            }
            member.ExternalAttributes = item.Mode << 16;
            var value = Utf8.GetBytes(item.LinkTarget);
            using (var output = member.Open()) output.Write(value, 0, value.Length);
        }
    }
    static string FileField(BufferedStream source, bool allowEnd)
    {
        using (var data = new MemoryStream())
        {
            int b;
            while ((b = source.ReadByte()) > 0)
            {
                if (data.Length > 65536)
                    throw new InvalidDataException("A project file header is too long.");
                data.WriteByte((byte)b);
            }
            if (b == 0)
                return Utf8.GetString(data.ToArray());
            if (allowEnd && data.Length == 0)
                return null;
            throw new EndOfStreamException("The project file header is incomplete.");
        }
    }
    internal void AddFiles(Host host, string prefix, Stream stream, ZipArchive archive)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        var buffer = new byte[131072];
        using (var source = new BufferedStream(stream, 65536))
        {
            string path;
            while ((path = FileField(source, true)) != null)
            {
                string name = Member(prefix, path);
                long size;
                Entry item;
                if (!Int64.TryParse(FileField(source, false), NumberStyles.None, CultureInfo.InvariantCulture,
                                    out size) ||
                    !Entries.TryGetValue(name, out item) || item.Kind != 'f' || item.Size != size ||
                    !seen.Add(name))
                    throw new InvalidDataException("A project file changed while it was being saved: " + name);
                var member = archive.CreateEntry(name, CompressionLevel.Optimal);
                member.ExternalAttributes = item.Mode << 16;
                using (var output = member.Open())
                {
                    while (size > 0)
                    {
                        if (host.Cancelled)
                            throw new OperationCanceledException("Project copy cancelled.");
                        int n = source.Read(buffer, 0, (int)Math.Min(buffer.Length, size));
                        if (n == 0)
                            throw new EndOfStreamException("The earlier project file is incomplete: " + name);
                        output.Write(buffer, 0, n);
                        size -= n;
                    }
                }
            }
        }
        if (seen.Count !=
            Entries.Values.Count(item => item.Kind == 'f' &&
                                         item.Name.StartsWith(prefix + "/", StringComparison.Ordinal)))
            throw new InvalidDataException("A project file disappeared while the ZIP was being written.");
    }
    internal void Verify(Host host, string path)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        ProjectZip.UnixCreator(path, Entries.Count, false);
        using (var data = File.OpenRead(path)) using (var archive = new ZipArchive(data, ZipArchiveMode.Read))
        {
            long total = 0;
            foreach (var member in archive.Entries)
            {
                if (host.Cancelled)
                    throw new OperationCanceledException("Project copy cancelled.");
                Entry entry;
                if (!Entries.TryGetValue(member.FullName, out entry) || !seen.Add(member.FullName) ||
                    member.Length != entry.Size)
                    throw new InvalidDataException("The ZIP's project file list or size differs from the source.");
                if (((uint)member.ExternalAttributes >> 16) != entry.Mode)
                    throw new InvalidDataException("The ZIP changed a Linux project file type or permissions: " + entry.Name);
                using (var stream = member.Open())
                {
                    if (entry.Kind == 'd' ? stream.ReadByte() != -1 : Host.Hash(stream) != entry.Digest)
                        throw new InvalidDataException("The saved project failed verification: " + entry.Name);
                }
                total += member.Length;
            }
            if (seen.Count != Entries.Count || total != Bytes)
                throw new InvalidDataException("The ZIP is missing project data.");
        }
    }

    internal static string AvailableName(string folder)
    {
        string stem = "HullCFD earlier projects " + DateTime.Now.ToString("yyyy-MM-dd");
        for (int i = 0;; i++)
        {
            string name = Path.Combine(folder, stem + (i == 0 ? "" : " (" + i + ")") + ".zip");
            if (!File.Exists(name) && !Directory.Exists(name))
                return name;
        }
    }
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security, uint creation,
                                            uint flags, IntPtr template);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern uint GetFinalPathNameByHandle(SafeFileHandle handle, StringBuilder path, uint capacity,
                                                uint flags);

    // Resolve drive-letter mappings including SUBST. A spelling outside the old folder can still name that folder.
    internal static string FinalDirectory(string directory, uint volumeFormat = 0)
    {
        using (var handle = CreateFile(directory, 0, 7, IntPtr.Zero, 3, 0x02000000, IntPtr.Zero))
        {
            if (handle.IsInvalid)
                throw new IOException("The project-copy folder could not be opened: " + directory);
            var path = new StringBuilder(512);
            uint size = GetFinalPathNameByHandle(handle, path, (uint)path.Capacity, volumeFormat);
            if (size >= path.Capacity)
            {
                path.EnsureCapacity(checked((int)size + 1));
                size = GetFinalPathNameByHandle(handle, path, (uint)path.Capacity, volumeFormat);
            }
            if (size == 0 || size >= path.Capacity)
                throw new IOException("The project's Windows storage location could not be verified.");
            string result = path.ToString();
            if (result.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase))
                result = @"\\" + result.Substring(8);
            else if (result.StartsWith(@"\\?\", StringComparison.Ordinal))
                result = result.Substring(4);
            if (result.StartsWith(@"\\", StringComparison.Ordinal))
            {
                string[] parts = result.Substring(2).Split('\\');
                if (parts.Length >= 2 &&
                    (String.Equals(parts[0], Environment.MachineName, StringComparison.OrdinalIgnoreCase) ||
                     String.Equals(parts[0], "localhost", StringComparison.OrdinalIgnoreCase) ||
                     parts[0] == "127.0.0.1") &&
                    parts[1].Length == 2 && Char.IsLetter(parts[1][0]) && parts[1][1] == '$')
                    result = parts[1][0] + @":\" + String.Join(@"\", parts.Skip(2));
            }
            return result.TrimEnd('\\');
        }
    }
    internal static string Volume(string directory)
    {
        // The GUID is stable across drive letters and mounted local volumes. SMB has no volume GUID.
        string final=FinalDirectory(directory);
        if (final.StartsWith(@"\\",StringComparison.Ordinal)) return Path.GetPathRoot(final);
        string volumePath=FinalDirectory(directory,1);
        int slash=volumePath.IndexOf('\\');
        return slash<0 ? volumePath : volumePath.Substring(0,slash);
    }
    internal static bool IsGuestShare(string directory)
    {
        return directory.StartsWith(@"\\wsl$\", StringComparison.OrdinalIgnoreCase) ||
               directory.StartsWith(@"\\wsl.localhost\", StringComparison.OrdinalIgnoreCase);
    }
    internal static long Free(string path)
    {
        ulong available, total, unused;
        if (!GetDiskFreeSpaceEx(Path.GetDirectoryName(path), out available, out total, out unused))
            throw new IOException("The destination's free space could not be checked.");
        return (long)Math.Min((ulong)Int64.MaxValue, available);
    }
    [System.Runtime.InteropServices.DllImport(
        "kernel32.dll", CharSet = System.Runtime.InteropServices.CharSet.Unicode, SetLastError = true)]
    static extern bool GetDiskFreeSpaceEx(string directory, out ulong free, out ulong total, out ulong unused);
    internal static string Format(long n)
    {
        return n >= 1073741824 ? (n / 1073741824.0).ToString("0.00") + " GiB"
               : n >= 1048576  ? (n / 1048576.0).ToString("0.0") + " MiB"
                               : n.ToString("N0") + " bytes";
    }
}
}
