param(
    [Parameter(Mandatory=$true)][string]$AppPath,
    [Parameter(Mandatory=$true)][int]$ServerPid,
    [Parameter(Mandatory=$true)][string]$StagingPath,
    [Parameter(Mandatory=$true)][string]$UpdateRoot,
    [Parameter(Mandatory=$true)][string]$Version
)
$ErrorActionPreference = 'Stop'
$logPath = Join-Path $env:TEMP 'AI-Dubber-Free-Update.log'
$started = $false
try {
    Start-Sleep -Seconds 3
    $deadline = (Get-Date).AddSeconds(45)
    while (Get-Process -Id $ServerPid -ErrorAction SilentlyContinue) {
        if ((Get-Date) -ge $deadline) {
            Stop-Process -Id $ServerPid -Force -ErrorAction SilentlyContinue
            break
        }
        Start-Sleep -Milliseconds 500
    }
    $source = Join-Path $StagingPath 'App'
    if (-not (Test-Path (Join-Path $source 'server.py'))) { throw 'Updated application files are missing.' }
    New-Item -ItemType Directory -Force -Path $AppPath | Out-Null
    Get-ChildItem -LiteralPath $source -Force | ForEach-Object {
        Copy-Item -LiteralPath $_.FullName -Destination $AppPath -Recurse -Force
    }
    $runBat = Join-Path $AppPath 'run.bat'
    if (-not (Test-Path $runBat)) { throw 'run.bat is missing after update.' }
    Start-Process -FilePath $env:ComSpec -ArgumentList @('/c', "`"$runBat`"") -WorkingDirectory $AppPath -WindowStyle Hidden
    $started = $true
    Set-Content -LiteralPath $logPath -Value "$(Get-Date -Format o) Updated to $Version and restarted from $AppPath" -Encoding UTF8
} catch {
    $details = "$(Get-Date -Format o)`r`n$($_ | Out-String)`r`n$($_.ScriptStackTrace)"
    try { Set-Content -LiteralPath $logPath -Value $details -Encoding UTF8 } catch {}
    if (-not $started) {
        try {
            $runBat = Join-Path $AppPath 'run.bat'
            if (Test-Path $runBat) {
                Start-Process -FilePath $env:ComSpec -ArgumentList @('/c', "`"$runBat`"") -WorkingDirectory $AppPath -WindowStyle Hidden
            }
        } catch {}
    }
} finally {
    Start-Sleep -Seconds 5
    try { Remove-Item -LiteralPath $UpdateRoot -Recurse -Force -ErrorAction SilentlyContinue } catch {}
}
