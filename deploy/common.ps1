# Shared helpers for the deploy scripts. Server details live in deploy\server.json (not in git).
#
# Remote commands must not contain single or double quotes: Windows PowerShell 5.1 mangles
# embedded double quotes when calling ssh.exe, and non-root logins wrap commands in sudo sh -c '...'.
$ErrorActionPreference = 'Stop'
$Script:Root = Split-Path -Parent $PSScriptRoot
$Script:KeyPath = Join-Path $env:USERPROFILE '.ssh\trading_ai_ed25519'
$Script:ConfigPath = Join-Path $PSScriptRoot 'server.json'

function Get-ServerConfig {
    if (-not (Test-Path $Script:ConfigPath)) {
        throw "No server configured yet. Run: .\deploy\deploy.ps1 -Server <server-ip> -User <user>"
    }
    $cfg = Get-Content $Script:ConfigPath -Raw | ConvertFrom-Json
    if (-not $cfg.port) { $cfg | Add-Member -NotePropertyName port -NotePropertyValue 22 -Force }
    return $cfg
}

function Save-ServerConfig([string]$Ip, [string]$User, [int]$Port = 22) {
    @{ ip = $Ip; user = $User; port = $Port } | ConvertTo-Json | Set-Content -Path $Script:ConfigPath -Encoding ascii
}

function Get-SshArgs($cfg) {
    return @('-i', $Script:KeyPath, '-p', "$($cfg.port)", '-o', 'StrictHostKeyChecking=accept-new',
             '-o', 'ConnectTimeout=15', '-o', 'LogLevel=ERROR', "$($cfg.user)@$($cfg.ip)")
}

# Windows PowerShell 5.1 turns anything a native program writes to stderr into an error record;
# with ErrorActionPreference=Stop that aborts the script. Run ssh/scp with Continue and rely on
# their exit codes instead.
function Invoke-Native([scriptblock]$Block) {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block } finally { $ErrorActionPreference = $prev }
}

function Format-RemoteCommand($cfg, [string]$Command) {
    if ($Command -match "[`"']") { throw "internal: remote command must not contain quotes" }
    if ($cfg.user -eq 'root') { return $Command }
    return "sudo -n sh -c '$Command'"
}

# Runs a command on the server as root (via sudo for non-root logins). Optional stdin text.
function Invoke-Remote($cfg, [string]$Command, [string]$InputText = $null) {
    $sshArgs = Get-SshArgs $cfg
    $remote = Format-RemoteCommand $cfg $Command
    if ($null -ne $InputText) {
        $OutputEncoding = New-Object System.Text.UTF8Encoding $false
        Invoke-Native { $InputText | & ssh @sshArgs $remote } | Out-Host
    } else {
        Invoke-Native { & ssh @sshArgs $remote } | Out-Host
    }
    return $LASTEXITCODE
}

function Get-Domain($cfg) {
    return ($cfg.ip -replace '\.', '-') + '.sslip.io'
}
