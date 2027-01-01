<#
.SYNOPSIS
  Ships a version that is broken from the start and counts how many requests fail
  before the healer removes it. Needs .\quickstart.ps1 first.

.DESCRIPTION
  A new version gets its pods one at a time (minReadySeconds in k8s/base), so the
  healer should stop it while most users are still on the old version.

.EXAMPLE
  .\scripts\test-canary.ps1
#>
param(
  [string]$Url = "http://127.0.0.1:80",
  [string]$HostHeader = "canary.127.0.0.1.nip.io"
)
$ErrorActionPreference = "Stop"

# The healer watches other apps too, so read only the events of this one.
function Get-HealerEvent { @(kubectl -n selfhealing logs deploy/healer --tail=-1 | Where-Object { $_ -like '*"namespace": "canary", "deployment": "canary-app"*' }) }

kubectl -n selfhealing rollout status deploy/healer --timeout=60s | Out-Null
if ($LASTEXITCODE -ne 0) { throw "The healer is not running. Run .\quickstart.ps1 first." }
kubectl -n canary rollout status deploy/canary-app --timeout=240s | Out-Null
if ($LASTEXITCODE -ne 0) { throw "The app is not ready." }

$load = Start-Job -ArgumentList $Url, $HostHeader -ScriptBlock {
  param($u, $h)
  while ($true) {
    $ok = $true
    try { Invoke-WebRequest "$u/work" -Headers @{ Host = $h } -TimeoutSec 5 -UseBasicParsing | Out-Null } catch { $ok = $false }
    [pscustomobject]@{ At = Get-Date; Ok = $ok }
    Start-Sleep -Milliseconds 100
  }
}
try {
  Start-Sleep -Seconds 8
  $requests = @(Receive-Job $load)
  if ($requests.Count -eq 0 -or @($requests | Where-Object { -not $_.Ok }).Count -gt 0) {
    throw "The app is not healthy through $Url."
  }

  $before = (Get-HealerEvent).Count
  kubectl -n canary set env deploy/canary-app "VERSION=broken-$(Get-Date -Format yyyyMMddHHmmss)" FAULT_MODE=true | Out-Null
  Write-Host "broken version shipped, waiting for the healer" -ForegroundColor Yellow

  $answer = $null
  $deadline = (Get-Date).AddSeconds(240)
  while (-not $answer -and (Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 2
    $all = @(Get-HealerEvent)
    if ($all.Count -gt $before) { $answer = $all[-1] }
  }
  $requests = @(Receive-Job $load)
} finally {
  Stop-Job $load
  Remove-Job $load -Force
}

if ($answer) { Write-Host "healer: $answer" } else { Write-Host "healer: no answer within 240s" }
if ($answer -notlike '*"rollback_complete"*') {
  throw "The broken version may still be live. Go back with: kubectl -n canary rollout undo deploy/canary-app"
}
if (@($requests | Select-Object -Last 5 | Where-Object { -not $_.Ok }).Count -gt 0) { throw "Requests are still failing." }
$failed = @($requests | Where-Object { -not $_.Ok })
if ($failed.Count -eq 0) { throw "No request failed, so the broken version never got traffic." }
$live = @($requests | Where-Object { $_.At -ge $failed[0].At -and $_.At -le $failed[-1].At })
Write-Host ("{0} of {1} requests failed ({2:N0}%) in the {3:N0}s the broken version was live" -f `
  $failed.Count, $live.Count, (100 * $failed.Count / $live.Count), ($failed[-1].At - $failed[0].At).TotalSeconds) -ForegroundColor Green
