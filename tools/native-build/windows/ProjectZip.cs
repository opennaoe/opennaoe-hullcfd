// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.IO;

namespace HullCFD
{
    internal static class ProjectZip
    {
        // ZipArchive sets external attributes but .NET Framework identifies their format as DOS.
        // PKWARE APPNOTE sections 4.3.12-16 and 4.4.2: the upper "version made by" byte selects
        // the system whose file types and permissions an extractor should use.
        internal static void UnixCreator(string path, int entries, bool write)
        {
            using (var file = new FileStream(path, FileMode.Open, write ? FileAccess.ReadWrite : FileAccess.Read,
                                             FileShare.Read))
            using (var reader = new BinaryReader(file))
            {
                // Our single-volume project ZIPs have no archive comment.
                long end = file.Length - 22;
                if (end < 0)
                    throw new InvalidDataException("The project ZIP is incomplete.");
                file.Position = end;
                if (reader.ReadUInt32() != 0x06054b50)
                    throw new InvalidDataException("The project ZIP has no end record.");
                file.Position = end + 12;
                long length = reader.ReadUInt32();
                long offset = reader.ReadUInt32();
                if (offset == UInt32.MaxValue || length == UInt32.MaxValue)
                {
                    file.Position = end - 20;
                    if (reader.ReadUInt32() != 0x07064b50)
                        throw new InvalidDataException("The project ZIP64 locator is missing.");
                    file.Position += 4;
                    long record = reader.ReadInt64();
                    if (record < 0 || record > end - 20 - 56)
                        throw new InvalidDataException("The project ZIP64 directory offset is invalid.");
                    file.Position = record;
                    if (reader.ReadUInt32() != 0x06064b50)
                        throw new InvalidDataException("The project ZIP64 end record is missing.");
                    file.Position = record + 40;
                    length = reader.ReadInt64();
                    offset = reader.ReadInt64();
                }
                if (offset < 0 || length < 0 || length > end || offset > end - length)
                    throw new InvalidDataException("The project ZIP directory is outside the archive.");
                long limit = offset + length;
                for (int i = 0; i < entries; ++i)
                {
                    file.Position = offset;
                    if (limit - offset < 46 || reader.ReadUInt32() != 0x02014b50)
                        throw new InvalidDataException("The project ZIP directory entry is incomplete.");
                    file.Position = offset + 5;
                    if (write)
                        file.WriteByte(3);
                    else if (reader.ReadByte() != 3)
                        throw new InvalidDataException("The project ZIP does not identify Linux file metadata.");
                    file.Position = offset + 28;
                    int nameLength = reader.ReadUInt16();
                    int extraLength = reader.ReadUInt16();
                    int commentLength = reader.ReadUInt16();
                    offset += 46L + nameLength + extraLength + commentLength;
                }
                if (offset != limit)
                    throw new InvalidDataException("The project ZIP directory differs from the earlier workspace.");
            }
        }
    }
}
