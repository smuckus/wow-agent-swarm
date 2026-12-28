# Drive only a newly launched disposable client. Post keys and clicks only to its window.
param([string] $Client, [string] $Account, [switch] $Buttons)
$ErrorActionPreference = 'Stop'
Add-Type -ReferencedAssemblies System.Drawing @'
using System;
using System.Runtime.InteropServices;
using System.Drawing;
public static class ParityClient {
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr w, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out Point point);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr hwnd, ref Point point);
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] static extern bool SetCursorPos(int x, int y);
    static Point prior, aimed;
    static bool moved;
    public static void Aim(IntPtr w, int x, int y) {
        aimed = new Point(x,y);
        if (!ClientToScreen(w, ref aimed) || WindowFromPoint(aimed) != w ||
            !GetCursorPos(out prior) || !SetCursorPos(aimed.X, aimed.Y))
            throw new InvalidOperationException("Game area is obscured");
        moved = true;
    }
    public static bool OnTarget(IntPtr w) {
        Point pos;
        return GetCursorPos(out pos) && pos == aimed && WindowFromPoint(pos) == w;
    }
    public static void RestoreCursor() {
        Point pos;
        if (moved && GetCursorPos(out pos) && pos == aimed) SetCursorPos(prior.X, prior.Y);
        moved = false;
    }
    [DllImport("user32.dll")]
    private static extern bool PrintWindow(IntPtr window, IntPtr dc, uint flags);
    [DllImport("user32.dll")]
    private static extern bool GetClientRect(IntPtr window, out System.Drawing.Rectangle rect);
    public static void Frame(IntPtr window) {
        System.Drawing.Rectangle r;
        if (!GetClientRect(window, out r) || r.Width != 800 || r.Height != 600)
            throw new InvalidOperationException("Expected 800x600 client");
        using (var bitmap = new System.Drawing.Bitmap(r.Width, r.Height))
        using (var png = new System.IO.MemoryStream()) {
            using (var graphics = System.Drawing.Graphics.FromImage(bitmap)) {
                IntPtr dc = graphics.GetHdc();
                try {
                    // PW_CLIENTONLY | PW_RENDERFULLCONTENT. Never capture the desktop.
                    if (!PrintWindow(window, dc, 3)) throw new InvalidOperationException("No frame");
                } finally { graphics.ReleaseHdc(dc); }
            }
            bitmap.Save(png, System.Drawing.Imaging.ImageFormat.Png);
            var output = Console.OpenStandardOutput();
            output.Write(BitConverter.GetBytes((int)png.Length), 0, 4);
            png.WriteTo(output);
            output.Flush();
        }
    }
    [DllImport("user32.dll", CharSet=CharSet.Unicode)]
    public static extern bool SetWindowText(IntPtr h, string text);
    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr h, uint msg, IntPtr key, IntPtr flags);
}
'@
function Assert-PrivateClient {
    if (Get-Process -Name "Battle.net","Agent" -ErrorAction SilentlyContinue) {
        throw 'Stop testing while Battle.net is running'
    }
}
function Send-ClientMessage([uint32] $Code, [int] $Key, [int] $Flags) {
    if ($game.HasExited -or $game.MainWindowHandle -ne $window -or
        ![ParityClient]::PostMessage($window, $Code, [IntPtr]$Key, [IntPtr]$Flags)) {
        throw "Lost the disposable WoW window on $Code ($window)"
    }
}
function Send-ClientKey([int] $Code) {
    Send-ClientMessage 0x100 $Code 1
    Send-ClientMessage 0x101 $Code 1
    Start-Sleep -Milliseconds 45
}
function Send-ClientText([string] $Text) {
    foreach ($letter in $Text.ToCharArray()) {
        Send-ClientMessage 0x102 ([int]$letter) 1
        Start-Sleep -Milliseconds 20
    }
}
if ($Buttons) { Assert-PrivateClient }
$game = Start-Process -FilePath (Join-Path $Client 'WoW.exe') -WorkingDirectory $Client -PassThru
try {
    $limit = [DateTime]::UtcNow.AddSeconds(16)
    do {
        Start-Sleep -Milliseconds 250
        $game.Refresh()
        $window = $game.MainWindowHandle
    } while ($window -eq [IntPtr]::Zero -and !$game.HasExited -and [DateTime]::UtcNow -lt $limit)
    Start-Sleep -Seconds 1
    $game.Refresh()
    $window = $game.MainWindowHandle
    if ($window -eq [IntPtr]::Zero) { throw "No graphical client window" }
    Start-Sleep -Seconds 3
    # Stock 800x600 login screen with no remembered username.
    $point = 407 + 315 * 65536
    Send-ClientMessage 0x201 1 $point
    Send-ClientMessage 0x202 0 $point
    Send-ClientText $Account
    Send-ClientKey 9
    Send-ClientText 'testpass'
    Send-ClientKey 13
    Start-Sleep -Seconds 5
    Send-ClientKey 13
    if ($Buttons) {
        # Mouse picking uses the OS cursor even for a window-specific message.
        # Keep only this temporary client above other windows without activating it.
        if (![ParityClient]::SetWindowPos($window,[IntPtr](-1),0,0,0,0,19)) {
            throw "Could not show the private game window"
        }
    }
    # Fixture closes stdin after the capture or on error.
    while ($null -ne ($command = [Console]::ReadLine())) {
        if ($Buttons) {
            Assert-PrivateClient
            if ($game.HasExited -or $game.MainWindowHandle -ne $window) { throw "Lost test client" }
            if ($command -eq 'frame') {
                [ParityClient]::Frame($window)
                [ParityClient]::RestoreCursor()
                continue
            } elseif ($command -eq 'broadcast') {
                if (![ParityClient]::SetWindowText($window, 'SoloCraft Swarmstream Viewer')) {
                    throw "Unable to label the test window"
                }
            } elseif ($command -match '^mouse (left_click|right_click|hover) (\d{1,3}) (\d{1,3})$') {
                $mode = $Matches[1]
                $x = [int]$Matches[2]
                $y = [int]$Matches[3]
                if ($x -ge 800 -or $y -ge 600) { throw "Outside client" }
                $point = $x + 65536 * $y
                [ParityClient]::Aim($window, $x, $y)
                Send-ClientMessage 0x200 0 $point
                Start-Sleep -Milliseconds 110
                if ($mode -ne 'hover') {
                    $down, $flag = if ($mode -eq 'left_click') { 0x201, 1 } else { 0x204, 2 }
                    if (![ParityClient]::OnTarget($window)) { throw "Pointer moved" }
                    Send-ClientMessage $down $flag $point
                    try { Start-Sleep -Milliseconds 60 }
                    finally { Send-ClientMessage ($down + 1) 0 $point }
                    Start-Sleep -Milliseconds 100
                    [ParityClient]::RestoreCursor()
                }
            } elseif ($command -match '^button (\d+) (\d+)$') {
                $key = [int]$Matches[1]
                $duration = [int]$Matches[2]
                if ($key -notin @(9,27,32,48,49,50,51,52,53,54,55,56,57,65,66,67,68,69,71,76,77,78,80,81,83,84,86,87,88,112,187,189) -or $duration -gt 2000) { throw "Invalid button" }
                Send-ClientMessage 0x100 $key 1
                try { Start-Sleep -Milliseconds $duration }
                finally { Send-ClientMessage 0x101 $key 1 }
            } else { throw "Unknown button request" }
            [Console]::WriteLine('done')
            continue
        }
        if ($command -ne 'route') { throw 'Unknown fixture request' }
        # Default W, A, D bindings. Three runs separated by stationary turns.
        foreach ($step in @('87 5000','65 500','87 2200','68 500','87 2400')) {
            $key, $duration = $step.Split(' ')
            Send-ClientMessage 0x100 $key 1
            Start-Sleep -Milliseconds $duration
            Send-ClientMessage 0x101 $key 1
            Start-Sleep -Milliseconds 450
        }
        [Console]::WriteLine('done')
    }
} finally {
    [ParityClient]::RestoreCursor()
    if (!$game.HasExited) {
        [void]$game.CloseMainWindow()
        if (!$game.WaitForExit(5000)) { $game.Kill() }
    }
}
