using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;

public static class SoloCraftWindowInput
{
    private static readonly string ClientPath = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
        @"Downloads\SoloCraft\SoloCraft 1.12.1\WoW.exe");

    [StructLayout(LayoutKind.Sequential)]
    private struct Point { public int X, Y; }

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct SecurityAttributes
    {
        public int Length;
        public IntPtr Descriptor;
        public int Inherit;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput
    {
        public int X, Y;
        public uint Data, Flags, Time;
        public UIntPtr ExtraInfo;
    }

    // The native INPUT union is as large as its mouse member on both architectures.
    [StructLayout(LayoutKind.Sequential)]
    private struct KeyInput
    {
        public ushort Key, Scan;
        public uint Flags, Time;
        public UIntPtr ExtraInfo;
    }

    [StructLayout(LayoutKind.Explicit)]
    private struct InputData
    {
        [FieldOffset(0)] public MouseInput Mouse;
        [FieldOffset(0)] public KeyInput Key;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Input { public uint Type; public InputData Data; }

    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("kernel32.dll")] private static extern bool GetNamedPipeClientSessionId(SafePipeHandle pipe, out uint sessionId);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(
        string sddl, uint revision, out IntPtr descriptor, IntPtr size);
    [DllImport("kernel32.dll")] private static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafePipeHandle CreateNamedPipe(string name, uint access, uint mode,
        uint instances, uint outputSize, uint inputSize, uint timeout, ref SecurityAttributes security);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll")] private static extern bool GetClientRect(IntPtr window, out Rect rect);
    [DllImport("user32.dll")] private static extern bool ClientToScreen(IntPtr window, ref Point point);
    [DllImport("user32.dll")] private static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] private static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] private static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr window, uint flags);
    [DllImport("user32.dll")] private static extern IntPtr GetDC(IntPtr window);
    [DllImport("user32.dll")] private static extern int ReleaseDC(IntPtr window, IntPtr dc);
    [DllImport("gdi32.dll")] private static extern uint GetPixel(IntPtr dc, int x, int y);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, Input[] input, int size);

    private static bool IsBattleNetProcess(Process process)
    {
        string name = process.ProcessName;
        if (name.Equals("Battle.net", StringComparison.OrdinalIgnoreCase)
            || name.StartsWith("Battle.net ", StringComparison.OrdinalIgnoreCase)
            || name.Equals("Blizzard Update Agent", StringComparison.OrdinalIgnoreCase))
            return true;
        if (!name.Equals("Agent", StringComparison.OrdinalIgnoreCase)) return false;
        try
        {
            string path = process.MainModule.FileName;
            return path.IndexOf(@"\Battle.net\", StringComparison.OrdinalIgnoreCase) >= 0
                || path.IndexOf(@"\Blizzard Entertainment\", StringComparison.OrdinalIgnoreCase) >= 0;
        }
        catch (System.ComponentModel.Win32Exception) { return false; }
    }

    public static bool BattleNetRunning()
    {
        Process[] processes = Process.GetProcesses();
        try
        {
            foreach (Process process in processes)
            {
                try { if (IsBattleNetProcess(process)) return true; }
                catch (InvalidOperationException) { } // Process exited during enumeration.
            }
            return false;
        }
        finally { foreach (Process process in processes) process.Dispose(); }
    }

    private static void ExitForBattleNet()
    {
        try { if (!BattleNetRunning()) return; }
        catch (Exception) { } // Stop automation if Windows cannot enumerate processes.
        Environment.Exit(21);
    }

    public static System.Threading.Timer WatchForBattleNet()
    {
        ExitForBattleNet();
        return new System.Threading.Timer(_ => ExitForBattleNet(), null, 250, 250);
    }

    public static bool IsSameSession(SafePipeHandle pipe)
    {
        uint clientSession;
        return GetNamedPipeClientSessionId(pipe, out clientSession)
            && clientSession == Process.GetCurrentProcess().SessionId;
    }

    public static NamedPipeServerStream OpenLocalPipe(string name, string ownerSid)
    {
        // Mark only this pipe medium integrity so the signed-in user's ordinary client can write.
        // Its DACL still grants data access only to that user and denies network logons.
        string sddl = "D:P(D;;GA;;;NU)(A;;0x12019B;;;" + ownerSid + ")S:(ML;;NW;;;ME)";
        IntPtr descriptor;
        if (!ConvertStringSecurityDescriptorToSecurityDescriptor(sddl, 1, out descriptor, IntPtr.Zero))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());

        const uint duplex = 3, firstInstance = 0x80000, overlapped = 0x40000000;
        const uint rejectRemoteClients = 8;
        var security = new SecurityAttributes { Length = Marshal.SizeOf(typeof(SecurityAttributes)), Descriptor = descriptor };
        try
        {
            var handle = CreateNamedPipe(@"\\.\pipe\" + name, duplex | firstInstance | overlapped,
                rejectRemoteClients, 1, 512, 512, 0, ref security);
            if (handle.IsInvalid)
            {
                int error = Marshal.GetLastWin32Error();
                handle.Dispose();
                throw new System.ComponentModel.Win32Exception(error);
            }
            return new NamedPipeServerStream(PipeDirection.InOut, true, false, handle);
        }
        finally { LocalFree(descriptor); }
    }

    private static Process FindClient()
    {
        Process match = null;
        foreach (Process candidate in Process.GetProcessesByName("WoW"))
        {
            try
            {
                if (candidate.SessionId == Process.GetCurrentProcess().SessionId
                    && candidate.MainWindowHandle != IntPtr.Zero
                    && String.Equals(candidate.MainModule.FileName, ClientPath, StringComparison.OrdinalIgnoreCase))
                {
                    if (match != null) throw new InvalidOperationException("More than one SoloCraft window is open.");
                    match = candidate;
                }
            }
            catch (System.ComponentModel.Win32Exception) { }
        }
        if (match == null) throw new InvalidOperationException("The configured SoloCraft window was not found.");
        return match;
    }

    private static void RequireForeground(IntPtr window, int processId)
    {
        ExitForBattleNet();
        uint owner;
        if (GetForegroundWindow() != window || GetWindowThreadProcessId(window, out owner) == 0 || owner != processId)
            throw new InvalidOperationException("Bring the SoloCraft window to the foreground and try again.");
    }

    private static Point ScreenPoint(IntPtr window, Rect rect, double x, double y)
    {
        var point = new Point { X = (int)(rect.Right * x), Y = (int)(rect.Bottom * y) };
        if (!ClientToScreen(window, ref point) || GetAncestor(WindowFromPoint(point), 2) != window)
            throw new InvalidOperationException("Another window covers the SoloCraft control.");
        return point;
    }

    private static uint Sample(IntPtr dc, Point point)
    {
        uint color = GetPixel(dc, point.X, point.Y);
        if (color == UInt32.MaxValue) throw new InvalidOperationException("The SoloCraft screen could not be checked.");
        return color;
    }

    private static bool Gold(uint color)
    {
        return (color & 255) > 135 && ((color >> 8) & 255) > 100
            && ((color >> 8) & 255) > ((color >> 16) & 255) + 30;
    }

    private static bool Red(uint color)
    {
        return (color & 255) > 55 && (color & 255) > 2 * ((color >> 8) & 255)
            && (color & 255) > 2 * ((color >> 16) & 255);
    }

    private static bool LooksLikeGammySelection(IntPtr window, Rect rect)
    {
        IntPtr dc = GetDC(IntPtr.Zero);
        if (dc == IntPtr.Zero) throw new InvalidOperationException("The interactive desktop is unavailable.");
        try
        {
            return Gold(Sample(dc, ScreenPoint(window, rect, .85, .215)))
                && Gold(Sample(dc, ScreenPoint(window, rect, .90, .213)))
                && !Gold(Sample(dc, ScreenPoint(window, rect, .89, .137)))
                && Red(Sample(dc, ScreenPoint(window, rect, .44, .920)))
                && Red(Sample(dc, ScreenPoint(window, rect, .54, .925)));
        }
        finally { ReleaseDC(IntPtr.Zero, dc); }
    }

    private static void EnterWorld(IntPtr window, int processId)
    {
        Rect rect;
        if (!GetClientRect(window, out rect) || rect.Right < 640 || rect.Bottom < 480
            || !LooksLikeGammySelection(window, rect))
            throw new InvalidOperationException("The expected character selection screen and Enter World button were not verified.");
        // The selected second row is Gammy in this viewer account.
        var button = ScreenPoint(window, rect, .50, .923);

        Point previous;
        if (!GetCursorPos(out previous)) throw new InvalidOperationException("The mouse is unavailable.");
        RequireForeground(window, processId);
        if (!SetCursorPos(button.X, button.Y)) throw new InvalidOperationException("The mouse could not reach Enter World.");
        try
        {
            RequireForeground(window, processId);
            Point cursor;
            if (!GetCursorPos(out cursor) || cursor.X != button.X || cursor.Y != button.Y
                || GetAncestor(WindowFromPoint(cursor), 2) != window)
                throw new InvalidOperationException("The mouse left the SoloCraft button before the click.");
            var click = new[] {
                new Input { Data = new InputData { Mouse = new MouseInput { Flags = 2 } } },
                new Input { Data = new InputData { Mouse = new MouseInput { Flags = 4 } } },
            };
            if (SendInput((uint)click.Length, click, Marshal.SizeOf(typeof(Input))) != click.Length)
                throw new InvalidOperationException("Windows did not accept the SoloCraft click.");
        }
        finally
        {
            Thread.Sleep(100);
            Point cursor;
            if (GetCursorPos(out cursor) && cursor.X == button.X && cursor.Y == button.Y)
                SetCursorPos(previous.X, previous.Y);
        }
    }

    private static bool LooksLikeLogin(IntPtr window, Rect rect)
    {
        IntPtr dc = GetDC(IntPtr.Zero);
        if (dc == IntPtr.Zero) throw new InvalidOperationException("The interactive desktop is unavailable.");
        try
        {
            return Red(Sample(dc, ScreenPoint(window, rect, .46, .703)))
                && Red(Sample(dc, ScreenPoint(window, rect, .55, .703)))
                && !Red(Sample(dc, ScreenPoint(window, rect, .51, .620)));
        }
        finally { ReleaseDC(IntPtr.Zero, dc); }
    }

    // The standard disconnect dialog places a red Okay button over the login form.
    private static bool HasLoginDialog(IntPtr window, Rect rect)
    {
        IntPtr dc = GetDC(IntPtr.Zero);
        if (dc == IntPtr.Zero) throw new InvalidOperationException("The interactive desktop is unavailable.");
        try
        {
            return Red(Sample(dc, ScreenPoint(window, rect, .45, .515)))
                && Red(Sample(dc, ScreenPoint(window, rect, .56, .515)));
        }
        finally { ReleaseDC(IntPtr.Zero, dc); }
    }

    private static void ClickField(IntPtr window, int pid, Point point)
    {
        RequireForeground(window, pid);
        if (GetAncestor(WindowFromPoint(point), 2) != window || !SetCursorPos(point.X, point.Y))
            throw new InvalidOperationException("The SoloCraft login field is covered.");
        RequireForeground(window, pid);
        var click = new[] {
            new Input { Data = new InputData { Mouse = new MouseInput { Flags = 2 } } },
            new Input { Data = new InputData { Mouse = new MouseInput { Flags = 4 } } },
        };
        if (SendInput(2, click, Marshal.SizeOf(typeof(Input))) != 2)
            throw new InvalidOperationException("Windows rejected the SoloCraft login click.");
        Thread.Sleep(180);
    }

    private static void TypeField(IntPtr window, int pid, string value)
    {
        RequireForeground(window, pid);
        try
        {
            SendKeys.SendWait("^a");
            RequireForeground(window, pid);
            SendKeys.SendWait(System.Text.RegularExpressions.Regex.Replace(value, @"[+^%~(){}\[\]]", "{$0}"));
        }
        catch (ArgumentException)
        {
            throw new InvalidOperationException("Windows could not enter the SoloCraft login field.");
        }
    }

    public static string Login(string password)
    {
        ExitForBattleNet();
        if (String.IsNullOrEmpty(password) || password.Length > 64)
            throw new InvalidOperationException("Unsupported SoloCraft login input.");
        foreach (char c in password)
            if (c < 32 || c > 126) throw new InvalidOperationException("Unsupported SoloCraft login input.");
        using (Process client = FindClient())
        {
            IntPtr window = client.MainWindowHandle;
            int pid = client.Id;
            RequireForeground(window, pid);
            Rect rect;
            if (!GetClientRect(window, out rect) || rect.Right < 640 || rect.Bottom < 480 || !LooksLikeLogin(window, rect))
                throw new InvalidOperationException("The expected SoloCraft login form was not verified.");
            if (HasLoginDialog(window, rect))
            {
                ClickField(window, pid, ScreenPoint(window, rect, .50, .515));
                if (!LooksLikeLogin(window, rect) || HasLoginDialog(window, rect))
                    throw new InvalidOperationException("The SoloCraft login dialog did not clear.");
            }
            ClickField(window, pid, ScreenPoint(window, rect, .50, .525));
            TypeField(window, pid, "GAMEMASTER");
            ClickField(window, pid, ScreenPoint(window, rect, .50, .623));
            TypeField(window, pid, password);
            RequireForeground(window, pid);
            var submit = new[] {
                new Input { Type = 1, Data = new InputData { Key = new KeyInput { Key = 13 } } },
                new Input { Type = 1, Data = new InputData { Key = new KeyInput { Key = 13, Flags = 2 } } },
            };
            if (SendInput(2, submit, Marshal.SizeOf(typeof(Input))) != 2)
                throw new InvalidOperationException("Windows did not accept Enter in the SoloCraft login form.");
            Thread.Sleep(3000);
            RequireForeground(window, pid);
            if (LooksLikeLogin(window, rect) && !HasLoginDialog(window, rect))
                ClickField(window, pid, ScreenPoint(window, rect, .50, .703));
            for (int attempt = 0; attempt < 22; attempt++)
            {
                Thread.Sleep(500);
                RequireForeground(window, pid);
                if (!LooksLikeLogin(window, rect))
                {
                    try
                    {
                        EnterWorld(window, pid);
                        return "Signed in and clicked Enter World.";
                    }
                    catch (InvalidOperationException exception)
                    {
                        if (!exception.Message.StartsWith("The expected character selection screen")) throw;
                    }
                }
            }
            throw new InvalidOperationException("Login did not reach the verified Gammy character selection.");
        }
    }

    public static string Apply(byte action)
    {
        ExitForBattleNet();
        using (Process client = FindClient())
        {
            IntPtr window = client.MainWindowHandle;
            if (action == 0) return "SoloCraft window found in the current session.";
            if (action == 5)
            {
                if (GetForegroundWindow() != window) return "background";
                Rect rect;
                if (!GetClientRect(window, out rect) || rect.Right < 640 || rect.Bottom < 480) return "unknown";
                if (LooksLikeGammySelection(window, rect)) return "characters";
                return LooksLikeLogin(window, rect) ? "login" : "unknown";
            }
            if (GetForegroundWindow() != window && action == 2) SetForegroundWindow(window);
            for (int attempt = 0; attempt < 15 && GetForegroundWindow() != window; attempt++)
                Thread.Sleep(100);
            RequireForeground(window, client.Id);
            if (action == 1)
            {
                EnterWorld(window, client.Id);
                return "Clicked Enter World.";
            }
            if (action == 2)
            {
                foreach (string keys in new[] { "/", "^a", "/console reloadui", "{ENTER}" })
                {
                    RequireForeground(window, client.Id);
                    SendKeys.SendWait(keys);
                    Thread.Sleep(160);
                }
                return "Sent /console reloadui to SoloCraft.";
            }
            if (action == 6)
            {
                var tap = new[] {
                    new Input { Type = 1, Data = new InputData { Key = new KeyInput { Scan = 0x66, Flags = 8 } } },
                    new Input { Type = 1, Data = new InputData { Key = new KeyInput { Scan = 0x66, Flags = 10 } } },
                };
                if (SendInput(2, tap, Marshal.SizeOf(typeof(Input))) != 2)
                    throw new InvalidOperationException("Windows rejected the SoloCraft keepalive.");
                return "Sent the SoloCraft keepalive.";
            }
            throw new InvalidOperationException("Unknown SoloCraft action.");
        }
    }
}
