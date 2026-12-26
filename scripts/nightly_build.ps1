# Nightly job: refill the contact pool so the morning send always has stock.
#
# Runs in the evening because it is slow (SMTP probes and site scrapes, roughly
# a minute per company) and nothing about it is time critical. Sending is never
# blocked waiting on it.

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$logDir = Join-Path $root "logs"
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }
$script:log = Join-Path $logDir ("build-" + (Get-Date -Format "yyyy-MM-dd") + ".log")

function Write-Mailbot {
    # PowerShell's *>> redirection writes UTF-16, which most tools render as
    # mojibake. Capture every stream and write plain UTF-8 instead.
    param([Parameter(ValueFromRemainingArguments = $true)]$MailbotArgs)
    (& $script:python -m src.main @MailbotArgs *>&1) |
        Out-File -Append -Encoding utf8 $script:log
}

$script:python = "python"
$venv = Join-Path $root ".venv\Scripts\python.exe"
if (Test-Path $venv) { $script:python = $venv }

"=== build run $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') ===" | Out-File -Append -Encoding utf8 $script:log
# HN first: those contacts arrive already published, no inference needed.
# Three threads back, so a night the job does not run is caught up later.
Write-Mailbot hn --limit 60 --months 3
# Three discovery sources. YC has the better metadata, batch and team size, so it
# still runs first. GitHub org search reaches companies that never applied to an
# accelerator, which is the only way Toronto gets meaningful volume. VC
# portfolio pages add US and Canadian fund-backed companies.
Write-Mailbot discover --limit 60
# Companies that hire interns: the public list, then a batch of YC pages.
Write-Mailbot interns  --limit 60
Write-Mailbot yc-jobs  --limit 100
Write-Mailbot gh       --limit 60
Write-Mailbot vc       --limit 45
# Parked catch-all companies back in for the volume lane's guesses; a no-op
# unless VOLUME_GUESSES is on.
Write-Mailbot reopen-catchall --limit 20
Write-Mailbot enrich   --limit 100
# Next permutation for anyone whose guess hard-bounced, drafted just below.
Write-Mailbot retry-guesses
# Draft immediately, while the contacts this run just found are fresh, rather
# than leaving it to the morning. By the time anyone is awake the queue is
# already deep and already copied to Gmail Drafts, so the morning has nothing
# left to do but send. draft_run.ps1 tops the same queue up through the day.
Write-Mailbot queue    --limit 40
Write-Mailbot mirror   --limit 60
Write-Mailbot stats
"=== finished $(Get-Date -Format 'HH:mm:ss') exit=$LASTEXITCODE ===" | Out-File -Append -Encoding utf8 $script:log
