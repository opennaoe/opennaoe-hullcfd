// SPDX-License-Identifier: GPL-3.0-or-later
// SPDX-FileCopyrightText: 2026 OpenNAOE
using System;
using System.IO;

namespace HullCFD
{
    internal enum SetupKind { Fresh, Earlier, Repair, Update, Incomplete, Newer, Unknown }

    internal sealed class SetupInventory
    {
        internal SetupKind Kind;
        internal bool HasEarlier;
        internal string Distribution, Version, Problem;

        internal static SetupInventory Read()
        {
            var earlier = EarlierInstall.Inspect();
            var engine = File.Exists(Engine.RecordPath) ? Engine.Read() : null;
            return Describe(engine, engine == null ? null : Maintenance.InstalledVersion(engine), earlier.Found);
        }

        static System.Version NormalVersion(string text)
        {
            System.Version value;
            return System.Version.TryParse(text, out value)
                ? new System.Version(value.Major, value.Minor, Math.Max(0, value.Build), Math.Max(0, value.Revision))
                : null;
        }

        internal static SetupInventory Describe(EngineRecord engine, string version, bool earlier)
        {
            var item = new SetupInventory { HasEarlier = earlier, Distribution = engine == null ? Engine.Prefix : engine.Name, Version = version };
            var installed = NormalVersion(version);
            if (engine == null) item.Kind = earlier ? SetupKind.Earlier : SetupKind.Fresh;
            else if (installed != null && installed > NormalVersion(Package.Version)) item.Kind = SetupKind.Newer;
            else if (engine.Phase != "ready") item.Kind = SetupKind.Incomplete;
            else if (installed == null) item.Kind = SetupKind.Unknown;
            else item.Kind = installed < NormalVersion(Package.Version) ? SetupKind.Update : SetupKind.Repair;
            return item;
        }

        internal bool CanInstall { get { return Kind != SetupKind.Newer && Kind != SetupKind.Unknown; } }
        internal bool HasEngine { get { return Kind == SetupKind.Repair || Kind == SetupKind.Update || Kind == SetupKind.Incomplete; } }
    }
}
