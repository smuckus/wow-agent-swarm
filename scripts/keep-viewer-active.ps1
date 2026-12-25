param(
    [ValidateRange(10, 3600)]
    [int]$IntervalSeconds = 45,
    [string]$ClientPath = (Join-Path $env:USERPROFILE 'Downloads\SoloCraft\SoloCraft 1.12.1\WoW.exe'),
    [switch]$Check
)

$client = Get-Item -LiteralPath $ClientPath -ErrorAction Stop
if ($client.PSIsContainer -or $client.Extension -ne '.exe') {
    throw 'ClientPath must point to the viewer executable.'
}

$source = @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class WowViewerInput
{
    [StructLayout(LayoutKind.Sequential)]
    public struct MOUSEINPUT
    {
        public int dx;
        public int dy;
        public uint mouseData;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct KEYBDINPUT
    {
        public ushort wVk;
        public ushort wScan;
        public uint dwFlags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    [StructLayout(LayoutKind.Explicit)]
    public struct INPUTUNION
    {
        [FieldOffset(0)] public MOUSEINPUT mi;
        [FieldOffset(0)] public KEYBDINPUT ki;
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct INPUT
    {
        public uint type;
        public INPUTUNION U;
    }

    [DllImport("user32.dll")]
    private static extern uint SendInput(uint count, INPUT[] inputs, int size);

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

    [DllImport("kernel32.dll")]
    private static extern IntPtr OpenProcess(uint access, bool inherit, uint processId);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    private static extern bool QueryFullProcessImageName(IntPtr process, uint flags, StringBuilder path, ref uint length);

    [DllImport("kernel32.dll")]
    private static extern bool CloseHandle(IntPtr handle);

    public static IntPtr ForegroundClient(string expectedPath)
    {
        IntPtr window = GetForegroundWindow();
        uint processId;
        if (window == IntPtr.Zero || GetWindowThreadProcessId(window, out processId) == 0)
            return IntPtr.Zero;

        const uint queryLimitedInformation = 0x1000;
        IntPtr process = OpenProcess(queryLimitedInformation, false, processId);
        if (process == IntPtr.Zero)
            return IntPtr.Zero;
        try
        {
            var path = new StringBuilder(32768);
            uint length = (uint)path.Capacity;
            return QueryFullProcessImageName(process, 0, path, ref length)
                && String.Equals(path.ToString(), expectedPath, StringComparison.OrdinalIgnoreCase)
                ? window : IntPtr.Zero;
        }
        finally
        {
            CloseHandle(process);
        }
    }

    public static bool TapF15(IntPtr expectedWindow)
    {
        if (expectedWindow == IntPtr.Zero || GetForegroundWindow() != expectedWindow)
            return false;

        const ushort scanF15 = 0x66;
        const uint keyUp = 0x0002;
        const uint scanCode = 0x0008;

        INPUT[] inputs = new INPUT[2];
        inputs[0].type = 1;
        inputs[0].U.ki.wScan = scanF15;
        inputs[0].U.ki.dwFlags = scanCode;
        inputs[1].type = 1;
        inputs[1].U.ki.wScan = scanF15;
        inputs[1].U.ki.dwFlags = scanCode | keyUp;

        return SendInput((uint)inputs.Length, inputs, Marshal.SizeOf(typeof(INPUT))) == inputs.Length;
    }
}
'@

Add-Type -TypeDefinition $source -ErrorAction Stop
Add-Type -Path (Join-Path $PSScriptRoot 'solocraft-window-input.cs') -ReferencedAssemblies 'System.Windows.Forms.dll'

if ($Check) {
    Write-Host "Client: $($client.FullName)"
    Write-Host "Client is in the foreground: $([WowViewerInput]::ForegroundClient($client.FullName) -ne [IntPtr]::Zero)"
    return
}

Write-Host "Keeping $($client.FullName) active while it is in the foreground (Ctrl+C to stop)."

$battleNetWatch = [SoloCraftWindowInput]::WatchForBattleNet()
try {
    while ($true) {
        $window = [WowViewerInput]::ForegroundClient($client.FullName)
        if ($window -ne [IntPtr]::Zero -and ![SoloCraftWindowInput]::BattleNetRunning()) {
            [void][WowViewerInput]::TapF15($window)
        }

        Start-Sleep -Seconds $IntervalSeconds
    }
} finally { $battleNetWatch.Dispose() }
