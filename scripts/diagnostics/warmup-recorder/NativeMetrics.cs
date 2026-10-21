using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;

namespace SynapseRecorder {
    public static class NativeMetrics {
        [StructLayout(LayoutKind.Sequential)] struct FileTime { public uint Low, High; public ulong Value { get { return ((ulong)High << 32) | Low; } } }
        [StructLayout(LayoutKind.Sequential)] struct MemoryStatus {
            public uint Length, Load; public ulong TotalPhysical, AvailablePhysical, TotalPage, AvailablePage, TotalVirtual, AvailableVirtual, Extended;
        }
        [StructLayout(LayoutKind.Sequential, CharSet=CharSet.Unicode)] struct ProcessEntry {
            public uint Size, Usage, Id; public UIntPtr Heap; public uint Module, Threads, ParentId; public int Priority; public uint Flags;
            [MarshalAs(UnmanagedType.ByValTStr, SizeConst=260)] public string Name;
        }
        [StructLayout(LayoutKind.Sequential)] struct IoCounters { public ulong ReadOps, WriteOps, OtherOps, ReadBytes, WriteBytes, OtherBytes; }
        [StructLayout(LayoutKind.Explicit, Size=16)] struct CounterValue { [FieldOffset(0)] public uint Status; [FieldOffset(8)] public double Value; }
        [DllImport("kernel32.dll")] static extern bool GetSystemTimes(out FileTime idle, out FileTime kernel, out FileTime user);
        [DllImport("kernel32.dll")] static extern bool GlobalMemoryStatusEx(ref MemoryStatus status);
        [DllImport("kernel32.dll")] static extern IntPtr CreateToolhelp32Snapshot(uint flags, uint id);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Process32FirstW(IntPtr snapshot, ref ProcessEntry entry);
        [DllImport("kernel32.dll", CharSet=CharSet.Unicode)] static extern bool Process32NextW(IntPtr snapshot, ref ProcessEntry entry);
        [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);
        [DllImport("kernel32.dll")] static extern bool GetProcessIoCounters(IntPtr process, out IoCounters counters);
        [DllImport("iphlpapi.dll")] static extern uint GetExtendedTcpTable(IntPtr table, ref int size, bool order, int family, int tableClass, uint reserved);
        [DllImport("pdh.dll", CharSet=CharSet.Unicode)] static extern uint PdhOpenQueryW(string source, UIntPtr data, out IntPtr query);
        [DllImport("pdh.dll", CharSet=CharSet.Unicode)] static extern uint PdhAddEnglishCounterW(IntPtr query, string path, UIntPtr data, out IntPtr counter);
        [DllImport("pdh.dll")] static extern uint PdhCollectQueryData(IntPtr query);
        [DllImport("pdh.dll")] static extern uint PdhGetFormattedCounterValue(IntPtr counter, uint format, out uint type, out CounterValue value);
        [DllImport("pdh.dll")] static extern uint PdhCloseQuery(IntPtr query);
        static ulong previousIdle, previousTotal;
        static IntPtr diskQuery, diskBusy, diskLatency;
        static bool diskAttempted;

        public sealed class SystemSample { public double? CpuPercent; public ulong? TotalMemory, AvailableMemory; public uint? MemoryLoad; public double? DiskBusyPercent, DiskLatencyMs; }
        public sealed class ProcessSample { public int Id, ParentId; public string Name, Path; public long? WorkingSet, PrivateBytes; public double? CpuSeconds; public ulong? ReadBytes, WriteBytes; public string StartedUtc; }
        public sealed class Listener { public int Id, Port; }

        public static SystemSample System() {
            var sample = new SystemSample();
            FileTime idle, kernel, user;
            if (GetSystemTimes(out idle, out kernel, out user)) {
                ulong total = kernel.Value + user.Value;
                if (previousTotal > 0 && total > previousTotal && idle.Value >= previousIdle) {
                    sample.CpuPercent = Math.Round(Math.Max(0, Math.Min(100, 100.0 * (1.0 - (double)(idle.Value - previousIdle) / (total - previousTotal)))), 2);
                }
                previousIdle = idle.Value; previousTotal = total;
            }
            var memory = new MemoryStatus(); memory.Length = (uint)Marshal.SizeOf(memory);
            if (GlobalMemoryStatusEx(ref memory)) { sample.TotalMemory = memory.TotalPhysical; sample.AvailableMemory = memory.AvailablePhysical; sample.MemoryLoad = memory.Load; }
            try {
                if (!diskAttempted) {
                    diskAttempted = true;
                    if (PdhOpenQueryW(null, UIntPtr.Zero, out diskQuery) == 0) {
                        PdhAddEnglishCounterW(diskQuery, @"\PhysicalDisk(_Total)\% Disk Time", UIntPtr.Zero, out diskBusy);
                        PdhAddEnglishCounterW(diskQuery, @"\PhysicalDisk(_Total)\Avg. Disk sec/Transfer", UIntPtr.Zero, out diskLatency);
                        PdhCollectQueryData(diskQuery);
                    }
                } else if (diskQuery != IntPtr.Zero && PdhCollectQueryData(diskQuery) == 0) {
                    uint type; CounterValue value;
                    if (diskBusy != IntPtr.Zero && PdhGetFormattedCounterValue(diskBusy, 0x200, out type, out value) == 0 && value.Status <= 1 && !double.IsNaN(value.Value) && !double.IsInfinity(value.Value)) sample.DiskBusyPercent = Math.Round(value.Value, 2);
                    if (diskLatency != IntPtr.Zero && PdhGetFormattedCounterValue(diskLatency, 0x200, out type, out value) == 0 && value.Status <= 1 && !double.IsNaN(value.Value) && !double.IsInfinity(value.Value)) sample.DiskLatencyMs = Math.Round(value.Value * 1000, 3);
                }
            } catch { /* Optional counters may be unavailable; null is not zero. */ }
            return sample;
        }

        public static ProcessSample[] Processes() {
            var list = new List<ProcessSample>();
            IntPtr snapshot = CreateToolhelp32Snapshot(2, 0);
            if (snapshot == new IntPtr(-1)) return list.ToArray();
            try {
                var entry = new ProcessEntry(); entry.Size = (uint)Marshal.SizeOf(entry);
                bool more = Process32FirstW(snapshot, ref entry);
                while (more) {
                    string lower = (entry.Name ?? "").ToLowerInvariant();
                    if (lower.Contains("python") || lower.Contains("chrome") || lower.Contains("chromium") || lower.Contains("supervisor") || lower.Contains("redis") || lower.Contains("electron") || lower.Contains("shuzhi") || lower.Contains("synapse") || lower.Contains("\u6570\u667a") || lower == "backend.exe" || lower == "playwright-worker.exe" || lower == "celery-worker.exe") {
                        var item = new ProcessSample { Id=(int)entry.Id, ParentId=(int)entry.ParentId, Name=entry.Name };
                        try {
                            using (var process = Process.GetProcessById(item.Id)) {
                                try { item.Path = process.MainModule.FileName; } catch { }
                                try { item.StartedUtc = process.StartTime.ToUniversalTime().ToString("o"); item.CpuSeconds=process.TotalProcessorTime.TotalSeconds; item.WorkingSet=process.WorkingSet64; item.PrivateBytes=process.PrivateMemorySize64; } catch { }
                                try { IoCounters io; if (GetProcessIoCounters(process.Handle, out io)) { item.ReadBytes=io.ReadBytes; item.WriteBytes=io.WriteBytes; } } catch { }
                            }
                        } catch { }
                        list.Add(item);
                    }
                    more = Process32NextW(snapshot, ref entry);
                }
            } finally { CloseHandle(snapshot); }
            return list.ToArray();
        }

        public static Listener[] Listeners() {
            var result = new List<Listener>(); int size=0;
            GetExtendedTcpTable(IntPtr.Zero, ref size, false, 2, 5, 0);
            if (size <= 0 || size > 16 * 1024 * 1024) return result.ToArray();
            IntPtr buffer=Marshal.AllocHGlobal(size);
            try {
                if (GetExtendedTcpTable(buffer, ref size, false, 2, 5, 0) != 0) return result.ToArray();
                int count=Marshal.ReadInt32(buffer);
                for (int i=0; i<count && 4 + (i+1)*24 <= size; i++) {
                    int offset=4+i*24;
                    if (Marshal.ReadInt32(buffer, offset) != 2) continue;
                    uint address=(uint)Marshal.ReadInt32(buffer, offset+4);
                    if (address != 0 && address != 0x0100007f) continue;
                    uint port=(uint)Marshal.ReadInt32(buffer, offset+8);
                    result.Add(new Listener { Id=Marshal.ReadInt32(buffer, offset+20), Port=(int)(((port & 255)<<8) | ((port>>8)&255)) });
                }
            } finally { Marshal.FreeHGlobal(buffer); }
            return result.ToArray();
        }
        public static void Close() { if (diskQuery != IntPtr.Zero) { PdhCloseQuery(diskQuery); diskQuery=IntPtr.Zero; } }
    }
}
