# Drive only a newly launched disposable client. Never send input to the desktop.
param([string] $Client, [string] $Account)
$ErrorActionPreference = 'Stop'
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class ParityClient {
    [DllImport("user32.dll")]
    public static extern bool PostMessage(IntPtr h, uint msg, IntPtr key, IntPtr flags);
}
'@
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
    # Fixture closes stdin after the capture or on error.
    while ($null -ne ($command = [Console]::ReadLine())) {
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
    if (!$game.HasExited) {
        [void]$game.CloseMainWindow()
        if (!$game.WaitForExit(5000)) { $game.Kill() }
    }
}
