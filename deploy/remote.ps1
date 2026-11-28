# Run Trading AI commands on the cloud server from your laptop.
#   .\deploy\remote.ps1 status
#   .\deploy\remote.ps1 strategy list
#   .\deploy\remote.ps1 strategy approve 3
#   .\deploy\remote.ps1 kill-switch reset
#   .\deploy\remote.ps1 rollback-check  (before rolling back to an image without short selling)
#   .\deploy\remote.ps1 logs          (last 100 log lines)
#   .\deploy\remote.ps1 restart       (restart all services)
. "$PSScriptRoot\common.ps1"
$cfg = Get-ServerConfig
$cmdArgs = @($args)
if ($cmdArgs.Count -eq 0) { $cmdArgs = @('status') }

$safe = @($cmdArgs | ForEach-Object { if ("$_" -notmatch '^[A-Za-z0-9_=.\-]+$') { throw "Unsupported argument: $_" }; "$_" })
switch ($safe[0]) {
    'logs'    { $cmd = 'cd /opt/trading-ai && docker compose logs --tail 100 app' }
    'restart' { $cmd = 'cd /opt/trading-ai && docker compose restart app' }
    default   { $cmd = 'cd /opt/trading-ai && docker compose exec -T app trading-ai ' + ($safe -join ' ') }
}
exit (Invoke-Remote $cfg $cmd)
