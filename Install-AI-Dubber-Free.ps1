$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms

function Refresh-Path {
    $machinePath = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machinePath;$userPath"
}

function Has-Python310 {
    try {
        $version = & py -3 -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $version) {
            $parts = $version.Trim().Split('.')
            return ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 9))
        }
    } catch {}
    try {
        $version = & python -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $version) {
            $parts = $version.Trim().Split('.')
            return ([int]$parts[0] -gt 3 -or ([int]$parts[0] -eq 3 -and [int]$parts[1] -ge 9))
        }
    } catch {}
    return $false
}

function Install-WingetPackage([string]$PackageId, [string]$DisplayName) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        throw "winget is unavailable. Install $DisplayName manually, then run this installer again."
    }
    $result = Start-Process -FilePath 'winget' -ArgumentList @(
        'install', '--exact', '--id', $PackageId,
        '--accept-package-agreements', '--accept-source-agreements'
    ) -Wait -PassThru -NoNewWindow
    if ($result.ExitCode -ne 0) { throw "Installing $DisplayName failed (winget exit $($result.ExitCode))." }
    Refresh-Path
}

try {
    if ([System.Threading.Thread]::CurrentThread.GetApartmentState() -ne [System.Threading.ApartmentState]::STA) {
        throw 'The installer requires PowerShell STA mode. Run Install.bat from the extracted ZIP.'
    }
    if (-not (Has-Python310)) {
        $answer = [System.Windows.Forms.MessageBox]::Show(
            'Python 3.9 or newer is required. Install Python 3.10 now?',
            'AI Dubber Free - Python required', 'YesNo', 'Question'
        )
        if ($answer -ne 'Yes') { exit 1 }
        Install-WingetPackage 'Python.Python.3.10' 'Python 3.10'
        if (-not (Has-Python310)) { throw 'Python is still unavailable. Close the installer and run it again.' }
    }

    Refresh-Path
    if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -or -not (Get-Command ffprobe -ErrorAction SilentlyContinue)) {
        $answer = [System.Windows.Forms.MessageBox]::Show(
            'FFmpeg and ffprobe are required to create MP3/MP4 files. Install FFmpeg now?',
            'AI Dubber Free - FFmpeg required', 'YesNo', 'Question'
        )
        if ($answer -ne 'Yes') { throw 'Install FFmpeg before using Generate MP3 and Export MP4.' }
        Install-WingetPackage 'Gyan.FFmpeg' 'FFmpeg'
        if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -or -not (Get-Command ffprobe -ErrorAction SilentlyContinue)) {
            throw 'FFmpeg was installed, but Windows cannot find ffmpeg/ffprobe yet. Sign out or restart Windows, then run AI Dubber Free again.'
        }
    }

    $dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
    $dialog.Description = 'Choose where to install AI Dubber Free'
    $dialog.ShowNewFolderButton = $true
    $dialog.SelectedPath = Join-Path $env:LOCALAPPDATA 'Programs\AI Dubber Free'
    if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { exit 0 }
    $destination = $dialog.SelectedPath
    $source = Join-Path $PSScriptRoot 'App'
    if (-not (Test-Path (Join-Path $source 'server.py'))) { throw 'Application files are missing from the installer package.' }
    New-Item -ItemType Directory -Force -Path $destination | Out-Null
    Copy-Item -Path (Join-Path $source '*') -Destination $destination -Recurse -Force

    $desktop = [Environment]::GetFolderPath('Desktop')
    $shortcutPath = Join-Path $desktop 'AI Dubber Free.lnk'
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Join-Path $destination 'run.bat'
    $shortcut.WorkingDirectory = $destination
    $shortcut.Description = 'Start AI Dubber Free'
    $shortcut.Save()

    [System.Windows.Forms.MessageBox]::Show(
        "AI Dubber Free is installed. A Desktop shortcut was created.`n`nInternet is required for Edge TTS (Render) or Gemini TTS.`n`nLocation: $destination",
        'AI Dubber Free - Installation complete', 'OK', 'Information'
    ) | Out-Null
    Start-Process -FilePath (Join-Path $destination 'run.bat') -WorkingDirectory $destination
} catch {
    $logPath = Join-Path $env:TEMP 'AI-Dubber-Free-Install.log'
    $details = "$(Get-Date -Format o)`r`n$($_ | Out-String)`r`n$($_.ScriptStackTrace)"
    try { Set-Content -LiteralPath $logPath -Value $details -Encoding UTF8 } catch {}
    [System.Windows.Forms.MessageBox]::Show("$($_.Exception.Message)`r`n`r`nDetails saved to: $logPath", 'AI Dubber Free - Installation failed', 'OK', 'Error') | Out-Null
    exit 1
}
