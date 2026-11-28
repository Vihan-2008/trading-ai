# Deploys (or updates) Trading AI on your cloud server.
#   Oracle Cloud (free):  .\deploy\deploy.ps1 -Server 203.0.113.10 -User ubuntu
#   Root-login servers:   .\deploy\deploy.ps1 -Server 203.0.113.10
#   Later updates:        .\deploy\deploy.ps1
# Uploads the last COMMITTED version of the code, so commit your changes first.
param([string]$Server, [string]$User = 'root', [int]$Port = 22, [switch]$SkipStart)
. "$PSScriptRoot\common.ps1"

if ($Server) { Save-ServerConfig $Server $User $Port }
$cfg = Get-ServerConfig
$domain = Get-Domain $cfg
if (-not (Test-Path $Script:KeyPath)) { throw "SSH key not found at $Script:KeyPath" }

Push-Location $Script:Root
try {
    $dirty = Invoke-Native { git status --porcelain --untracked-files=no }
    if ($dirty) { Write-Host "Note: you have uncommitted changes; they will NOT be deployed." -ForegroundColor Yellow }

    Write-Host "Connecting to $($cfg.user)@$($cfg.ip)..." -ForegroundColor Cyan
    if ((Invoke-Remote $cfg 'echo connected') -ne 0) {
        throw "Could not SSH into the server (or sudo needs a password). Check the IP, user and that the SSH key was added."
    }

    Write-Host "Uploading code..." -ForegroundColor Cyan
    $tar = Join-Path $env:TEMP 'trading-ai.tar'
    Invoke-Native { git archive --format=tar -o $tar HEAD }
    if ($LASTEXITCODE -ne 0) { throw "git archive failed." }
    Invoke-Native { & scp -i $Script:KeyPath -P "$($cfg.port)" -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR -q $tar "$($cfg.user)@$($cfg.ip):/tmp/trading-ai.tar" }
    if ($LASTEXITCODE -ne 0) { throw "Upload failed." }
    Remove-Item $tar
    if ((Invoke-Remote $cfg 'mkdir -p /opt/trading-ai && tar -xf /tmp/trading-ai.tar -C /opt/trading-ai && rm /tmp/trading-ai.tar && chmod +x /opt/trading-ai/deploy/*.sh') -ne 0) {
        throw "Could not unpack the code on the server."
    }

    Write-Host "Preparing server (first run takes a few minutes)..." -ForegroundColor Cyan
    if ((Invoke-Remote $cfg 'sh /opt/trading-ai/deploy/server-setup.sh') -ne 0) { throw "Server setup failed." }
    if ($SkipStart) { Write-Host "Setup done (start skipped)."; return }

    Write-Host "Starting services..." -ForegroundColor Cyan
    $code = Invoke-Remote $cfg "sh /opt/trading-ai/deploy/remote-deploy.sh $domain"
    if ($code -eq 3) {
        Write-Host "The dashboard needs a password before it can go online." -ForegroundColor Yellow
        & "$PSScriptRoot\set-secrets.ps1" -NoRestart
        $code = Invoke-Remote $cfg "sh /opt/trading-ai/deploy/remote-deploy.sh $domain"
    }
    if ($code -ne 0) { throw "Deployment failed (exit $code). See the output above." }

    Write-Host ""
    Write-Host "Trading AI is running 24/7 on your server." -ForegroundColor Green
    Write-Host "Dashboard: https://$domain   (user: admin, your dashboard password)"
    Write-Host "The HTTPS certificate can take a minute to appear the first time."
}
finally { Pop-Location }
