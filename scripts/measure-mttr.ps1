<#
.SYNOPSIS
  Shows and times a self-heal, the way users see it. Needs .\quickstart.ps1 first.

.DESCRIPTION
  Each run ships a new version, waits until it is green, sends it steady traffic
  through the ingress, then breaks it at runtime. The healer has to notice and
  roll back. MTTR here = first failed request -> last failed request.

.EXAMPLE
  .\scripts\measure-mttr.ps1                 # one run
  .\scripts\measure-mttr.ps1 -Iterations 5   # five runs + average
#>
param(
  [int]$Iterations = 1,
  [string]$Url = "http://127.0.0.1:80",
  [string]$HostHeader = "canary.127.0.0.1.nip.io"
)
$ErrorActionPreference = "Stop"

# The healer watches other apps too, so read only the events of this one.
function Get-HealerEvent { @(kubectl -n selfhealing logs deploy/healer --tail=-1 | Where-Object { $_ -like '*"namespace": "canary", "deployment": "canary-app"*' }) }

kubectl -n selfhealing rollout status deploy/healer --timeout=60s | Out-Null
if ($LASTEXITCODE -ne 0) { throw "The healer is not running. Run .\quickstart.ps1 first." }
$healerEnv = (kubectl -n selfhealing get deploy healer -o json | Out-String | ConvertFrom-Json).spec.template.spec.containers[0].env
$cooldown = [int]($healerEnv | Where-Object { $_.name -eq "COOLDOWN" }).value
$results = @()

for ($run = 1; $run -le $Iterations; $run++) {
  if ($run -gt 1) {
    Write-Host "waiting ${cooldown}s for the healer's cooldown"
    Start-Sleep -Seconds ($cooldown + 5)
  }
  Write-Host "=== run $run/$Iterations" -ForegroundColor Cyan
  kubectl -n canary set env deploy/canary-app "VERSION=run-$(Get-Date -Format yyyyMMddHHmmss)" | Out-Null
  kubectl -n canary rollout status deploy/canary-app --timeout=240s | Out-Null
  if ($LASTEXITCODE -ne 0) { throw "The new version did not become ready." }
  Write-Host "new version is green"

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
    Start-Sleep -Seconds 12
    $requests = @(Receive-Job $load)
    if ($requests.Count -eq 0 -or @($requests | Where-Object { -not $_.Ok }).Count -gt 0) {
      throw "The app was not healthy through $Url before the fault."
    }

    $before = (Get-HealerEvent).Count
    # Break every pod. Through the API server, because a port-forward reaches only one.
    foreach ($pod in (kubectl -n canary get pods -l app.kubernetes.io/name=app -o name)) {
      $name = $pod -replace '^pod/', ''
      try { kubectl get --raw "/api/v1/namespaces/canary/pods/${name}:8080/proxy/fault/on" 2>$null | Out-Null } catch {}
    }
    Write-Host "fault injected, waiting for the healer" -ForegroundColor Yellow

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

  if (-not $answer) { throw "The healer did not answer within 240s." }
  Write-Host "healer: $answer"
  if ($answer -notlike '*"rollback_complete"*') { throw "The rollback did not work." }
  if (@($requests | Select-Object -Last 5 | Where-Object { -not $_.Ok }).Count -gt 0) { throw "Requests are still failing." }
  $failed = @($requests | Where-Object { -not $_.Ok })
  if ($failed.Count -eq 0) { throw "No request failed, so there is nothing to time." }
  $mttr = ($failed[-1].At - $failed[0].At).TotalSeconds
  Write-Host ("users saw errors for {0:N1}s ({1} of {2} requests failed)" -f $mttr, $failed.Count, $requests.Count) -ForegroundColor Green
  $results += $mttr
}

$m = $results | Measure-Object -Average -Minimum -Maximum
Write-Host ("`nMTTR over {0} run(s): avg {1:N1}s (min {2:N1}s, max {3:N1}s)" -f $m.Count, $m.Average, $m.Minimum, $m.Maximum) -ForegroundColor Green
