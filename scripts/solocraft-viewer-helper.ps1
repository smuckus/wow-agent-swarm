param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('start', 'status', 'enter-world', 'reload-ui', 'stop', 'login', 'screen-status', 'keepalive')]
    [string]$Action
)

$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId
if ($sessionId -eq 0) { throw 'An interactive Windows session is required.' }
$pipeName = "WowSwarm-SoloCraft-v4-$sessionId-$($identity.User.Value)"
$opcodes = @{ status = 0; 'enter-world' = 1; 'reload-ui' = 2; stop = 3; login = 4; 'screen-status' = 5; keepalive = 6 }

function Invoke-ViewerAction([byte]$Opcode, [int]$ConnectTimeout = 1500, [string]$TargetPipe = $pipeName) {
    $access = [IO.Pipes.PipeAccessRights]::ReadData -bor [IO.Pipes.PipeAccessRights]::WriteData `
        -bor [IO.Pipes.PipeAccessRights]::Synchronize
    $pipe = [IO.Pipes.NamedPipeClientStream]::new('.', $TargetPipe, $access,
        [IO.Pipes.PipeOptions]::Asynchronous, [Security.Principal.TokenImpersonationLevel]::Identification,
        [IO.HandleInheritability]::None)
    try {
        $pipe.Connect($ConnectTimeout)
        $pipe.WriteByte($Opcode)
        if ($Opcode -eq 4) {
            $secret = [Console]::In.ReadLine()
            if (!$secret -or $secret.Length -gt 64 -or $secret -match '[^ -~]') {
                throw 'Unsupported SoloCraft login input.'
            }
            $data = [Text.Encoding]::ASCII.GetBytes($secret)
            try {
                $pipe.WriteByte($data.Length)
                $pipe.Write($data, 0, $data.Length)
            } finally {
                [Array]::Clear($data, 0, $data.Length)
                $secret = $null
            }
        }
        $pipe.Flush()
        $buffer = [byte[]]::new(512)
        $read = $pipe.ReadAsync($buffer, 0, $buffer.Length)
        $replyTimeout = if ($Opcode -eq 4) { 25000 } else { 5000 }
        if (!$read.Wait($replyTimeout)) { throw 'The SoloCraft helper did not reply.' }
        $pipe.WriteByte(0)
        [Text.Encoding]::UTF8.GetString($buffer, 0, $read.Result)
    } finally {
        $pipe.Dispose()
    }
}

if ($Action -ne 'start') {
    try { $reply = Invoke-ViewerAction $opcodes[$Action] }
    catch [TimeoutException] { exit 20 }
    if (!$reply) { exit 20 }
    if (!$reply.StartsWith('OK ')) { throw ($reply -replace '^ERR ', '') }
    Write-Output $reply.Substring(3)
    return
}

try {
    $reply = Invoke-ViewerAction 0 200
    Write-Output ('Helper is already running. ' + ($reply -replace '^(OK|ERR) ', ''))
    return
} catch [TimeoutException] { }

# Embed the reviewed source before elevation. The elevated process does not execute
# scripts or read executable commands from the shared workspace or from the pipe.
$sourcePath = Join-Path $PSScriptRoot 'solocraft-window-input.cs'
Add-Type -TypeDefinition ([IO.File]::ReadAllText($sourcePath)) -ReferencedAssemblies 'System.Windows.Forms.dll'
if ([SoloCraftWindowInput]::BattleNetRunning()) { throw 'Close Battle.net before starting the SoloCraft helper.' }
$source = [IO.File]::ReadAllText($sourcePath).Replace("'", "''")
$server = @'
$ErrorActionPreference = 'Stop'
$source = '__SOURCE__'
Add-Type -TypeDefinition $source -ReferencedAssemblies 'System.Windows.Forms.dll'
$battleNetWatch = [SoloCraftWindowInput]::WatchForBattleNet()

# The initial viewer installation used a separate elevated F15 loop.
# Match its encoded source and session before retiring that instance.
$sessionId = [Diagnostics.Process]::GetCurrentProcess().SessionId
$legacyProcesses = Get-CimInstance Win32_Process -Filter "Name = 'powershell.exe' AND SessionId = $sessionId"
foreach ($legacy in $legacyProcesses) {
    if ($legacy.CommandLine -notmatch '(?i)-EncodedCommand\s+"?([A-Za-z0-9+/=]+)') { continue }
    try { $legacyCode = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($Matches[1])) }
    catch [FormatException] { continue }
    if ($legacyCode.Contains('Local\SoloCraftKeepalive-') -and
        $legacyCode.Contains('[WowViewerInput]::TapF15($window)') -and
        $legacyCode.Contains('[WowViewerInput]::ForegroundClient($client.FullName)')) {
        Stop-Process -Id $legacy.ProcessId -ErrorAction Stop
    }
}

[void][SoloCraftWindowInput]::SetProcessDPIAware()
$pipe = [SoloCraftWindowInput]::OpenLocalPipe('__PIPE__', '__OWNER__')
function Invoke-LocalLogin($Pipe) {
    $length = [byte[]]::new(1)
    $read = $Pipe.ReadAsync($length, 0, 1)
    if (!$read.Wait(2000) -or $read.Result -ne 1 -or $length[0] -eq 0 -or $length[0] -gt 64) {
        throw 'Invalid SoloCraft login input.'
    }
    $data = [byte[]]::new($length[0])
    try {
        $offset = 0
        while ($offset -lt $data.Length) {
            $read = $Pipe.ReadAsync($data, $offset, $data.Length - $offset)
            if (!$read.Wait(2000) -or $read.Result -eq 0) { throw 'Incomplete SoloCraft login input.' }
            $offset += $read.Result
        }
        [SoloCraftWindowInput]::Login([Text.Encoding]::ASCII.GetString($data))
    } finally { [Array]::Clear($data, 0, $data.Length) }
}
try {
    while ($true) {
        $pipe.WaitForConnection()
        try {
            if (![SoloCraftWindowInput]::IsSameSession($pipe.SafePipeHandle)) { continue }
            $buffer = [byte[]]::new(1)
            $read = $pipe.ReadAsync($buffer, 0, 1)
            if (!$read.Wait(2000) -or $read.Result -ne 1) { continue }
            $stop = $buffer[0] -eq 3
            if ($stop) {
                $text = 'OK SoloCraft helper stopped.'
            } else {
                try {
                    if ($buffer[0] -eq 4) { $text = 'OK ' + (Invoke-LocalLogin $pipe) }
                    else { $text = 'OK ' + [SoloCraftWindowInput]::Apply($buffer[0]) }
                }
                catch { $text = 'ERR ' + $_.Exception.GetBaseException().Message }
            }
            $reply = [Text.Encoding]::UTF8.GetBytes($text)
            $pipe.Write($reply, 0, $reply.Length)
            $pipe.Flush()
            # Give the client time to read the reply before Windows discards it on disconnect.
            $read = $pipe.ReadAsync($buffer, 0, 1)
            [void]$read.Wait(2000)
            if ($stop) { break }
        } catch [IO.IOException] {
            # The client may exit while the helper is waiting or sending its reply.
        } finally {
            if ($pipe.IsConnected) { $pipe.Disconnect() }
        }
    }
} finally { $pipe.Dispose(); $battleNetWatch.Dispose() }
'@
$server = $server.Replace('__OWNER__', $identity.User.Value).Replace('__PIPE__', $pipeName).Replace('__SOURCE__', $source)
$bytes = [Text.Encoding]::UTF8.GetBytes($server)
$compressed = [IO.MemoryStream]::new()
$gzip = [IO.Compression.GZipStream]::new($compressed, [IO.Compression.CompressionMode]::Compress, $true)
try { $gzip.Write($bytes, 0, $bytes.Length) }
finally { $gzip.Dispose() }
$payload = [Convert]::ToBase64String($compressed.ToArray())
$compressed.Dispose()
$loader = @'
$bytes = [IO.MemoryStream]::new([Convert]::FromBase64String('__PAYLOAD__'))
$gzip = [IO.Compression.GZipStream]::new($bytes, [IO.Compression.CompressionMode]::Decompress)
$reader = [IO.StreamReader]::new($gzip)
try { $code = $reader.ReadToEnd() } finally { $reader.Dispose() }
& ([scriptblock]::Create($code))
'@
$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($loader.Replace('__PAYLOAD__', $payload)))
if ($encoded.Length -gt 30000) { throw 'The embedded helper is too large for the Windows launch command.' }
Write-Output 'Opening one Windows approval prompt for the SoloCraft session helper.'
$process = Start-Process -Verb RunAs -PassThru -FilePath (Join-Path $PSHOME 'powershell.exe') `
    -WorkingDirectory $env:SystemRoot -ArgumentList @(
        '-NoProfile', '-STA', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', $encoded
    )
Write-Output "Waiting for SoloCraft helper PID $($process.Id)."
$reply = Invoke-ViewerAction 0 12000
if (!$reply.StartsWith('OK ')) { throw ($reply -replace '^ERR ', '') }
foreach ($version in @('v3', 'v2')) {
    try { [void](Invoke-ViewerAction 3 250 ($pipeName.Replace('-v4-', "-$version-"))) }
    catch [TimeoutException] { }
}
Write-Output "SoloCraft helper ready (PID $($process.Id)). $($reply.Substring(3))"
