param(
    [Parameter(Mandatory)][string]$Compiler,
    [Parameter(Mandatory)][string]$Payload,
    [Parameter(Mandatory)][string]$Version,
    [string]$PreviousPayload,
    [string]$PreviousVersion = '0.0.0',
    [string]$ScratchRoot = $env:TEMP
)
$ErrorActionPreference = 'Stop'
$compilerPath = (Resolve-Path -LiteralPath $Compiler).Path
$payloadPath = (Resolve-Path -LiteralPath $Payload).Path
$older = if ($PreviousPayload) { (Resolve-Path -LiteralPath $PreviousPayload).Path } else { $payloadPath }
if ($Version -eq $PreviousVersion -or @($Version,$PreviousVersion).Where({$_ -notmatch '^\d+\.\d+\.\d+(?:-test\.\d+)?$'})) { throw 'Invalid test versions' }
$id = 'AramHex-QA-' + [guid]::NewGuid().ToString('N')
$root = Join-Path (Resolve-Path -LiteralPath $ScratchRoot).Path $id
$appDir = Join-Path $root 'installed'
$userDir = Join-Path $root 'userdata'
$key = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\${id}_is1"
if ((Test-Path -LiteralPath $root) -or (Test-Path -LiteralPath $key)) { throw 'Test identity already in use' }
$null = New-Item -ItemType Directory -Path $root,$userDir
$utf8NoBom = [Text.UTF8Encoding]::new($false)
function Write-Utf8NoBom([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, $utf8NoBom)
}
$sentinel = Join-Path $userDir 'config.json'
Write-Utf8NoBom $sentinel '{"send_usage":false,"show_winrate":false}'
$hash = (Get-FileHash -LiteralPath $sentinel).Hash
$savedHome = $env:ARAMHEX_HOME
$env:ARAMHEX_HOME = $userDir
$runKey = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
$runName = 'AramHex'
$hadRunValue = $false
$savedRunValue = $null
if (Test-Path -LiteralPath $runKey) {
    $existingRun = Get-ItemProperty -LiteralPath $runKey -Name $runName -ErrorAction SilentlyContinue
    if ($null -ne $existingRun) {
        $hadRunValue = $true
        $savedRunValue = $existingRun.$runName
    }
}
$outside = $inside = $null

function Invoke-Checked([string]$Program,[string[]]$Arguments) {
    $proc = Start-Process -FilePath $Program -ArgumentList $Arguments -WindowStyle Hidden -PassThru
    if (-not $proc.WaitForExit(180000)) { $proc.Kill(); throw "Timeout: $Program" }
    if ($proc.ExitCode -ne 0) { throw "Exit $($proc.ExitCode): $Program" }
}
function Build-Setup([string]$Data,[string]$Label) {
    & $compilerPath '/Qp' "/O$root" "/DInstallerId=$id" "/DPayloadDir=$Data" "/DAppVersion=$Label" (Join-Path $PSScriptRoot 'LolHex.iss') | Out-Host
    if ($LASTEXITCODE) { throw "ISCC failed: $Label" }
    return Join-Path $root "AramHex-Setup-$Label.exe"
}
function Install-Checked([string]$Setup,[string]$Label,[string]$BinaryVersion) {
    $exe = Join-Path $appDir 'AramHex.exe'
    Invoke-Checked $Setup @('/CURRENTUSER','/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/NOICONS','/NOAUTOSTART=1','/TASKS=""',('/DIR="'+$appDir+'"'))
    $entry = Get-ItemProperty -LiteralPath $key
    if ($entry.DisplayVersion -ne $Label -or $entry.InstallLocation.TrimEnd('\') -ne $appDir) { throw 'Unexpected uninstall record' }
    $report = Join-Path $root ('gui-'+[guid]::NewGuid()+'.json')
    Invoke-Checked $exe @('--self-test-gui',('"'+$report+'"'))
    $result = Get-Content -Raw -LiteralPath $report -Encoding utf8 | ConvertFrom-Json
    if (-not ($result.success -and $result.gui_ok -and $result.ocr_ok) -or $result.platform -ne 'windows' -or $result.version -ne $BinaryVersion) { throw "Installed EXE failed: $Label" }
    if ((Get-FileHash -LiteralPath $sentinel).Hash -ne $hash) { throw 'User settings changed' }
}

try {
    $first = Build-Setup $older $PreviousVersion
    $second = Build-Setup $payloadPath $Version
    $oldBinary = if ($PreviousPayload) { $PreviousVersion } else { $Version }
    Install-Checked $first $PreviousVersion $oldBinary
    $obsolete = Join-Path $appDir '_internal\obsolete-qa.txt'
    Write-Utf8NoBom $obsolete 'obsolete'
    Install-Checked $second $Version $Version
    if (Test-Path -LiteralPath $obsolete) { throw 'Upgrade retained obsolete file' }
    Install-Checked $first $PreviousVersion $oldBinary
    $uninstaller = Join-Path $appDir 'unins000.exe'
    $probeDir = New-Item -ItemType Directory -Path (Join-Path $root 'unrelated')
    $probe = Join-Path $probeDir.FullName 'AramHex.exe'
    Copy-Item -LiteralPath "$env:SystemRoot\System32\ping.exe" -Destination $probe
    $outside = Start-Process -FilePath $probe -ArgumentList '-t','127.0.0.1' -WindowStyle Hidden -PassThru
    $installedExe = Join-Path $appDir 'AramHex.exe'
    Copy-Item -LiteralPath $probe -Destination $installedExe -Force
    $inside = Start-Process -FilePath $installedExe -ArgumentList '-t','127.0.0.1' -WindowStyle Hidden -PassThru
    if (-not (Test-Path -LiteralPath $runKey)) { $null = New-Item -Path $runKey -Force }
    Set-ItemProperty -LiteralPath $runKey -Name $runName -Value ('"' + $installedExe + '" --minimized')
    Invoke-Checked $uninstaller @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART')
    if ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $installedExe) -or -not $inside.HasExited -or $outside.HasExited) { throw 'Uninstall isolation check failed' }
    if ($null -ne (Get-ItemProperty -LiteralPath $runKey -Name $runName -ErrorAction SilentlyContinue)) { throw 'Uninstall did not remove matching Run autostart value' }
    if ((Get-FileHash -LiteralPath $sentinel).Hash -ne $hash) { throw 'Uninstall changed user settings' }
    # 路径隔离清自启：当 Run\AramHex 指向其他目录的 AramHex.exe 时，卸载当前安装不得误删
    Install-Checked $first $PreviousVersion $oldBinary
    $otherRun = '"' + $probe + '" --minimized'
    Set-ItemProperty -LiteralPath $runKey -Name $runName -Value $otherRun
    Invoke-Checked $uninstaller @('/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART')
    $afterOther = Get-ItemProperty -LiteralPath $runKey -Name $runName -ErrorAction SilentlyContinue
    if ($null -eq $afterOther -or $afterOther.$runName -ne $otherRun) { throw 'Uninstall removed unrelated Run autostart value' }
    if ((Get-FileHash -LiteralPath $sentinel).Hash -ne $hash) { throw 'Second uninstall changed user settings' }
    Write-Host "PASS: install, upgrade, full-installer downgrade, EXE self-tests, settings retention, path-scoped uninstall & autostart cleanup. Reports: $root"
} finally {
    foreach ($probeProcess in @($inside,$outside)) { if ($probeProcess -and -not $probeProcess.HasExited) { $probeProcess.Kill() } }
    if ($hadRunValue) {
        if (-not (Test-Path -LiteralPath $runKey)) { $null = New-Item -Path $runKey -Force }
        Set-ItemProperty -LiteralPath $runKey -Name $runName -Value $savedRunValue
    } elseif (Test-Path -LiteralPath $runKey) {
        Remove-ItemProperty -LiteralPath $runKey -Name $runName -ErrorAction SilentlyContinue
    }
    $env:ARAMHEX_HOME = $savedHome
}
