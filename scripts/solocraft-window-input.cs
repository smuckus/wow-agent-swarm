using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Threading;
using System.Drawing;
using System.Text;
using Microsoft.Win32.SafeHandles;

public static class SoloCraftWindowInput
{
    private static readonly string ClientPath = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.UserProfile),
        @"Downloads\SoloCraft\SoloCraft 1.12.1\WoW.exe");

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [StructLayout(LayoutKind.Sequential)]
    private struct SecurityAttributes
    {
        public int Length;
        public IntPtr Descriptor;
        public int Inherit;
    }

    [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
    [DllImport("kernel32.dll")] private static extern bool GetNamedPipeClientSessionId(SafePipeHandle pipe, out uint sessionId);
    [DllImport("advapi32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool ConvertStringSecurityDescriptorToSecurityDescriptor(
        string sddl, uint revision, out IntPtr descriptor, IntPtr size);
    [DllImport("kernel32.dll")] private static extern IntPtr LocalFree(IntPtr memory);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern SafePipeHandle CreateNamedPipe(string name, uint access, uint mode,
        uint instances, uint outputSize, uint inputSize, uint timeout, ref SecurityAttributes security);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll")] private static extern bool GetClientRect(IntPtr window, out Rect rect);
    [DllImport("user32.dll")] private static extern bool PrintWindow(IntPtr window, IntPtr dc, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool SetWindowText(IntPtr window, string title);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr window, StringBuilder title, int capacity);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool PostMessage(IntPtr window, uint message, IntPtr parameter, IntPtr position);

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

    public const string WindowTitle = "SoloCraft Swarmstream Viewer";
    private static Process viewer;

    public static void StartViewer()
    {
        ExitForBattleNet();
        viewer = Process.Start(new ProcessStartInfo(ClientPath) {
            WorkingDirectory = Path.GetDirectoryName(ClientPath), UseShellExecute = false,
        });
        if (viewer == null) throw new InvalidOperationException("SoloCraft did not launch.");
    }

    private static IntPtr ViewerWindow()
    {
        ExitForBattleNet();
        if (viewer == null || viewer.HasExited) throw new InvalidOperationException("The dedicated viewer has exited.");
        viewer.Refresh();
        var window = viewer.MainWindowHandle;
        uint owner;
        if (window == IntPtr.Zero || GetWindowThreadProcessId(window, out owner) == 0 || owner != viewer.Id
            || viewer.SessionId != Process.GetCurrentProcess().SessionId)
            throw new InvalidOperationException("The dedicated viewer window is unavailable.");

        var title = new StringBuilder(128);
        GetWindowText(window, title, title.Capacity);
        if (title.ToString() != WindowTitle && !SetWindowText(window, WindowTitle))
            throw new InvalidOperationException("Could not label the dedicated viewer window.");
        return window;
    }

    private static Rect ClientBounds(IntPtr window)
    {
        Rect bounds;
        if (!GetClientRect(window, out bounds) || bounds.Right < 640 || bounds.Bottom < 480
            || bounds.Right > 7680 || bounds.Bottom > 4320)
            throw new InvalidOperationException("The viewer window has an unsupported size.");
        return bounds;
    }

    private static Color Sample(Bitmap image, double x, double y)
    {
        return image.GetPixel((int)(image.Width * x), (int)(image.Height * y));
    }

    private static bool Gold(Color pixel)
    {
        return pixel.R > 135 && pixel.G > 100 && pixel.G > pixel.B + 30;
    }

    private static bool Red(Color pixel)
    {
        return pixel.R > 55 && pixel.R > 2 * pixel.G && pixel.R > 2 * pixel.B;
    }

    private static bool Green(Color pixel)
    {
        return pixel.G > 85 && pixel.G > 3 * pixel.R && pixel.G > 3 * pixel.B;
    }

    private static bool DrawClient(IntPtr window, Bitmap image)
    {
        using (var graphics = Graphics.FromImage(image))
        {
            IntPtr dc = graphics.GetHdc();
            try { return PrintWindow(window, dc, 3); }
            finally { graphics.ReleaseHdc(dc); }
        }
    }

    private static string Screen(IntPtr window, Rect bounds)
    {
        using (var image = new Bitmap(bounds.Right, bounds.Bottom))
        {
            if (!DrawClient(window, image)) return "unknown";
            if (Red(Sample(image, .44, .920)) && Red(Sample(image, .56, .920))
                && Gold(Sample(image, .765, .137)) && Gold(Sample(image, .90, .137)))
                return "characters";
            if (Red(Sample(image, .46, .703)) && Red(Sample(image, .55, .703))
                && !Red(Sample(image, .51, .620)))
                return "login";
            if (Green(Sample(image, .095, .066)) && Green(Sample(image, .165, .066))
                && Gold(Sample(image, .120, .050)))
                return "world";
            return "unknown";
        }
    }

    private static int CountFieldMarks(Bitmap image, double top, double bottom)
    {
        int marks = 0;
        for (int y = (int)(image.Height * top); y < (int)(image.Height * bottom); y++)
            for (int x = (int)(image.Width * .444); x < (int)(image.Width * .576); x++)
            {
                var pixel = image.GetPixel(x, y);
                if (pixel.R > 120 && pixel.G > 120 && pixel.B > 120) marks++;
            }
        return marks;
    }

    private static void Send(IntPtr window, uint message, int parameter, int position)
    {
        ExitForBattleNet();
        uint owner;
        if (viewer == null || viewer.HasExited
            || GetWindowThreadProcessId(window, out owner) == 0 || owner != viewer.Id
            || !PostMessage(window, message, (IntPtr)parameter, (IntPtr)position))
            throw new InvalidOperationException("The dedicated viewer stopped accepting input.");
    }

    private static void Click(IntPtr window, Rect bounds, double x, double y)
    {
        int point = (int)(bounds.Right * x) | ((int)(bounds.Bottom * y) << 16);
        Send(window, 0x201, 1, point);
        Send(window, 0x202, 0, point);
        Thread.Sleep(150);
    }

    private static void Type(IntPtr window, string value)
    {
        foreach (char letter in value)
            Send(window, 0x102, letter, 1);
        Thread.Sleep(150);
    }

    private static void Press(IntPtr window, int key)
    {
        Send(window, 0x100, key, 1);
        Send(window, 0x101, key, unchecked((int)0xc0000001));
        Thread.Sleep(150);
    }

    public static string Recover(string password)
    {
        if (String.IsNullOrEmpty(password) || password.Length > 64)
            throw new InvalidOperationException("Unsupported SoloCraft login input.");
        foreach (char letter in password)
            if (letter < 32 || letter > 126) throw new InvalidOperationException("Unsupported SoloCraft login input.");

        IntPtr window = IntPtr.Zero;
        Rect bounds = new Rect();
        if (!viewer.HasExited)
        {
            window = ViewerWindow();
            if (Screen(window, ClientBounds(window)) != "login")
                throw new InvalidOperationException("The dedicated viewer login screen was not verified.");
            if (!viewer.CloseMainWindow() || !viewer.WaitForExit(3500))
                throw new InvalidOperationException("The disconnected viewer did not close.");
        }
        viewer.Dispose();
        StartViewer();
        bool ready = false;
        for (int attempt = 0; attempt < 50 && !viewer.HasExited; attempt++)
        {
            Thread.Sleep(250);
            try
            {
                window = ViewerWindow();
                bounds = ClientBounds(window);
                if (Screen(window, bounds) != "login") continue;
                ready = true;
                break;
            }
            catch (InvalidOperationException) { } // The new window is still starting.
        }
        if (!ready) throw new InvalidOperationException("The fresh viewer login screen was not verified.");

        // Credentials are sent only before the first login submission of this replacement process.
        Click(window, bounds, .50, .525);
        for (int index = 0; index < 32; index++) Send(window, 0x102, 8, 1);
        Type(window, "SWARMSTREAM");
        Press(window, 9);
        if (Screen(window, bounds) != "login")
            throw new InvalidOperationException("The viewer left the login screen.");
        using (var image = new Bitmap(bounds.Right, bounds.Bottom))
        {
            if (!DrawClient(window, image)) throw new InvalidOperationException("Could not verify the login fields.");
            int accountMarks = CountFieldMarks(image, .515, .537);
            int passwordMarks = CountFieldMarks(image, .613, .635);
            Type(window, password);
            if (!DrawClient(window, image)
                || Math.Abs(CountFieldMarks(image, .515, .537) - accountMarks) > 40
                || CountFieldMarks(image, .613, .635) - passwordMarks <= 12)
            {
                viewer.CloseMainWindow();
                throw new InvalidOperationException("The masked password field could not be verified.");
            }
        }
        Press(window, 13);
        return "Submitted sign-in in the dedicated viewer.";
    }

    public static string Apply(byte action)
    {
        ExitForBattleNet();
        if (action == 0) return "Dedicated SoloCraft session helper is ready.";
        if (action == 5 && viewer.HasExited) return "closed";
        IntPtr window = ViewerWindow();
        Rect bounds = ClientBounds(window);
        if (action == 5) return Screen(window, bounds);
        if (action == 1)
        {
            if (Screen(window, bounds) != "characters")
                throw new InvalidOperationException("The dedicated character screen was not verified.");
            Press(window, 13);
            return "Selected Enter World.";
        }
        if (action == 6)
        {
            // Vanilla ignores the old scan-less F15 for its input timer. A bare
            // modifier has no action binding and never goes to the foreground app.
            const int shift = 0x10;
            const int scan = 0x2a << 16;
            Send(window, 0x100, shift, scan | 1);
            Send(window, 0x101, shift, unchecked((int)0xc0000001) | scan);
            return "Sent the dedicated viewer keepalive.";
        }
        throw new InvalidOperationException("Unknown SoloCraft action.");
    }
}
