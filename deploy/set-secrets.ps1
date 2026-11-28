# Asks for the dashboard password and (optionally) an AI model key (free Groq/Gemini or
# paid Grok), a webhook, the US stocks data key (Tiingo) and the contact the SEC asks for
# (to read big investors' quarterly holdings), and stores them
# in /opt/trading-ai/.env on the server. Values are typed here, sent over SSH, and never
# written to this computer, to git, or to any chat.
param([switch]$NoRestart)
. "$PSScriptRoot\common.ps1"
$cfg = Get-ServerConfig

function Read-Secret([string]$Prompt) {
    $s = Read-Host -Prompt $Prompt -AsSecureString
    $b = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($s)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($b) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($b) }
}

$lines = @()

Write-Host ""
Write-Host "1) Dashboard password (you'll use it to log in from your phone/laptop)." -ForegroundColor Cyan
Write-Host "   Leave blank to keep the current one. Minimum 12 characters."
while ($true) {
    $pw = Read-Secret "   New dashboard password"
    if ($pw -eq '') { break }
    if ($pw.Length -lt 12) { Write-Host "   Too short, try again." -ForegroundColor Yellow; continue }
    if ($pw -cnotmatch '^[A-Za-z0-9!%*+,./:;<=>?@^_~-]+$') {
        Write-Host "   Use letters, numbers and these symbols only: ! % * + , . / : ; < = > ? @ ^ _ ~ -" -ForegroundColor Yellow
        continue
    }
    $pw2 = Read-Secret "   Repeat password"
    if ($pw -ne $pw2) { Write-Host "   Didn't match, try again." -ForegroundColor Yellow; continue }
    # Only an Argon2id hash leaves this computer. The password goes to the local Python on stdin.
    $py = Join-Path $Script:Root '.venv\Scripts\python.exe'
    if (-not (Test-Path $py)) { throw "Local Python env not found at $py. Run: .venv\Scripts\python -m pip install -e .[dev]" }
    $hashText = $pw | & $py -m trading_ai hash-password
    if ($LASTEXITCODE -ne 0 -or -not $hashText) { throw "Could not hash the dashboard password." }
    $b64 = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes(("$hashText").Trim()))
    $lines += "DASHBOARD_PASSWORD_HASH_B64=$b64"
    $lines += "DASHBOARD_PASSWORD="   # clears any old plain-text value on the server
    break
}

Write-Host ""
Write-Host "2) AI model for the agents - optional. Without one the system runs on rules only." -ForegroundColor Cyan
Write-Host "   1 = Groq    (FREE, key from https://console.groq.com/keys)   <- recommended"
Write-Host "   2 = Gemini  (FREE, key from https://aistudio.google.com/apikey)"
Write-Host "   3 = Grok    (paid, key from https://console.x.ai)"
Write-Host "   Enter = skip / keep current"
$choice = Read-Host "   Choose 1, 2, 3 or Enter"
$providers = @{ '1' = 'groq'; '2' = 'gemini'; '3' = 'xai' }
if ($providers.ContainsKey($choice)) {
    $provider = $providers[$choice]
    $aiKey = Read-Secret "   Paste your $provider API key"
    if ($aiKey -ne '') {
        $lines += "LLM_PROVIDER=$provider"
        $lines += "LLM_API_KEY=$aiKey"
    } else {
        Write-Host "   No key entered; AI model unchanged." -ForegroundColor Yellow
    }
}

Write-Host ""
Write-Host "3) Discord webhook URL for alerts - optional. Leave blank to skip/keep current." -ForegroundColor Cyan
$hook = Read-Secret "   Webhook URL"
if ($hook -ne '') { $lines += "ALERT_WEBHOOK_URL=$hook" }

Write-Host ""
Write-Host "4) Healthchecks.io ping URL - optional. Leave blank to keep the current one." -ForegroundColor Cyan
$ping = Read-Secret "   Ping URL"
if ($ping -ne '') { $lines += "HEALTHCHECKS_PING_URL=$ping" }

Write-Host ""
Write-Host "5) Gemini key for the SKEPTIC reviewer - optional, FREE, no billing. Leave blank to keep the current one." -ForegroundColor Cyan
$gemini = Read-Secret "   Gemini API key"
if ($gemini -ne '') { $lines += "GEMINI_API_KEY=$gemini" }
$alpha = Read-Secret "   Alpha Vantage news key (optional, free, no card)"
if ($alpha -ne '') { $lines += "ALPHA_VANTAGE_API_KEY=$alpha" }
$ndkey = Read-Secret "   NewsData.io key (optional, free, no card)"
if ($ndkey -ne '') { $lines += "NEWSDATA_API_KEY=$ndkey" }

Write-Host ""
Write-Host "6) US stocks price data - needed before the US books can trade. FREE key, no card:" -ForegroundColor Cyan
Write-Host "   sign up at https://www.tiingo.com, then open https://www.tiingo.com/account/api/token"
$tiingo = Read-Secret "   Tiingo API token (Enter = keep current)"
if ($tiingo -ne '') { $lines += "TIINGO_API_KEY=$tiingo" }

Write-Host ""
Write-Host "7) Big investors' holdings (banks, insurers, Berkshire...) come from the SEC, which asks every app" -ForegroundColor Cyan
Write-Host "   that reads its data for a name and contact email, e.g.  Jane Doe jane@example.com"
Write-Host "   It is sent only to sec.gov, in the request header. Enter = skip / keep current."
while ($true) {
    $secUa = (Read-Host "   Your name and email").Trim()
    if ($secUa -eq '') { break }
    if ($secUa -cmatch '^[A-Za-z0-9][A-Za-z0-9 .,@_+-]{2,149}$' -and $secUa.Contains('@')) {
        $lines += "SEC_USER_AGENT=$secUa"
        break
    }
    Write-Host "   Use letters, numbers, spaces and . , @ _ + - only, and include your email." -ForegroundColor Yellow
}

if ($lines.Count -eq 0) { Write-Host "Nothing changed."; exit 0 }

$code = Invoke-Remote $cfg 'sh /opt/trading-ai/deploy/update-env.sh' ($lines -join "`n")
if ($code -ne 0) { throw "Could not update secrets on the server." }
Remove-Variable pw, pw2, aiKey, hook, ping, gemini, alpha, ndkey, tiingo, secUa, lines, hashText -ErrorAction SilentlyContinue

if (-not $NoRestart) {
    $null = Invoke-Remote $cfg 'cd /opt/trading-ai && [ -f docker-compose.yml ] && docker compose ps -q app >/dev/null 2>&1 && docker compose up -d --force-recreate app && docker compose restart web || true'
}
Write-Host "Saved on the server." -ForegroundColor Green
