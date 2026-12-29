param(
    [string]$ExistingOrderId = "1339beca-41e5-443b-9f58-9161450f2df7"
)
$ErrorActionPreference = "Stop"
$ops = "http://127.0.0.1:8000"
$order = "http://127.0.0.1:8002"
$worker = "http://127.0.0.1:8001"
$configUrl = "$order/simulation/config"
$poolUrl = "$order/simulation/connection-pool"

function Require($condition, $message) {
    if (-not $condition) { throw $message }
}
function Send-Json($method, $uri, $payload) {
    Invoke-RestMethod -Method $method -Uri $uri -ContentType "application/json" -Body ($payload | ConvertTo-Json -Compress)
}

# Run only against the isolated, idle local business simulation.
$routes = (Invoke-RestMethod "$ops/openapi.json").paths
Require ($null -ne $routes.PSObject.Properties['/incidents/{incident_id}/workflows/order-config-agent']) "Restart Aegis Ops with F04 routes."
$baseline = Invoke-RestMethod $configUrl
Require ($baseline.dispatch_target -eq "inventory-worker") "Configuration must initially be healthy."
$pool = Invoke-RestMethod $poolUrl
Require ($pool.reserved -eq 0 -and $pool.active -eq 0 -and $pool.available -eq $pool.capacity) "Pool must be healthy and idle."
$known = Invoke-RestMethod "$order/orders/$ExistingOrderId"
Require ($known.status -eq "completed") "Expected an existing completed order."
$workerMetrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
Require ($workerMetrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker queue must be empty."
Require ($workerMetrics -match '(?m)^aegis_worker_consumption_paused\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker must be unpaused."
docker info --format "{{.ServerVersion}}" | Out-Null
Require ($LASTEXITCODE -eq 0) "Docker is not accessible from this terminal."

Write-Host "Waiting 65 seconds for clean Prometheus and log windows..."
Start-Sleep -Seconds 65
$job = $null
$probe = $null
$faultAttempted = $false
$cleanupOk = $false
try {
    $faultAttempted = $true
    $fault = Send-Json Put $configUrl @{dispatch_target="unavailable-worker"; expected_version=[int]$baseline.version}
    Require ($fault.version -eq $baseline.version + 1 -and $fault.dispatch_target -eq "unavailable-worker") "F04 injection failed."
    Start-Sleep -Seconds 7

    # Create exactly one test order and retain its identifiers even on HTTP 503.
    $body = @{sku="SKU-F04-ACCEPT"; quantity=1} | ConvertTo-Json -Compress
    $raw = @($body | curl.exe -sS --max-time 10 -X POST -H "Content-Type: application/json" --data-binary "@-" -w "`n%{http_code}" "$order/orders")
    Require ($LASTEXITCODE -eq 0 -and $raw.Count -ge 2) "Order probe HTTP request failed."
    $response = ($raw[0..($raw.Count-2)] -join "`n") | ConvertFrom-Json
    $probe = if ($response.detail -and $response.detail.order_id) { $response.detail } else { $response }
    Require ($raw[-1] -eq "503" -and $probe.code -eq "invalid_dispatch_target" -and $probe.config_version -eq $fault.version) "Expected version-tagged HTTP 503."
    Require (-not [string]::IsNullOrWhiteSpace($probe.order_id) -and -not [string]::IsNullOrWhiteSpace($probe.task_id)) "Failed order identifiers are missing."
    Write-Host "PASS: F04 configuration fault injected"
    $stored = Invoke-RestMethod "$order/orders/$($probe.order_id)"
    Require ($stored.status -eq "pending") "Failed order must remain readable and pending."
    Write-Host "PASS: Pending order preserved"
    $pool = Invoke-RestMethod $poolUrl
    Require ($pool.reserved -eq 0 -and $pool.available -gt 0) "Unexpected simultaneous pool fault."

    # Generate evidence by retrying the same order, without creating extra orders.
    $retryUrl = "$order/orders/$($probe.order_id)/dispatch"
    $job = Start-Job -ArgumentList $retryUrl -ScriptBlock {
        param($url)
        while ($true) {
            curl.exe -s --max-time 5 -X PUT -o NUL $url
            Start-Sleep -Seconds 2
        }
    }
    Start-Sleep -Seconds 18
    $incident = Send-Json Post "$ops/incidents" @{affected_service="order-api"; summary="Investigate suspected order dispatch configuration fault"}
    $path = "$ops/incidents/$($incident.incident_id)/workflows/order-config-agent"
    Write-Host "Running one real DeepSeek investigation..."
    $trace = Invoke-RestMethod -Method Post -Uri $path -TimeoutSec 180
    $trace | ConvertTo-Json -Depth 20 | Write-Host
    Require ($trace.status -eq "completed" -and $trace.confirmed -eq $true) "F04 diagnosis not confirmed. Inspect the printed trace."
    Require ($trace.verified_diagnosis.faulty_version -eq $fault.version -and $trace.verified_diagnosis.rollback_version -eq $baseline.version) "Verified versions do not match the experiment."
    Require ($trace.verified_diagnosis.current_version_error_count -gt 0 -and $trace.verified_diagnosis.log_error_count -gt 0) "Missing version-correlated evidence."
    Require ($null -eq $trace.diagnosis.suggested_action) "Read-only investigation attempted a recovery proposal."
    Write-Host "PASS: Real F04 diagnosis confirmed"
    $replay = Invoke-RestMethod "$path/$($trace.agent_run_id)"
    Require ($replay.agent_run_id -eq $trace.agent_run_id -and $replay.confirmed) "F04 trace replay failed."
    Write-Host "PASS: F04 trace persisted and replayed"
} finally {
    if ($job) {
        Stop-Job $job -ErrorAction SilentlyContinue
        Remove-Job $job -Force -ErrorAction SilentlyContinue
    }
    if ($faultAttempted) {
        try {
            $current = Invoke-RestMethod $configUrl
            # Manual test cleanup only; never overwrite an unrelated later revision.
            if ($current.version -eq $baseline.version + 1 -and $current.dispatch_target -eq "unavailable-worker") {
                $restored = Send-Json Put $configUrl @{dispatch_target="inventory-worker"; expected_version=[int]$current.version}
                Require ($restored.dispatch_target -eq "inventory-worker" -and $restored.version -eq $current.version + 1) "Manual config restoration failed."
                Write-Host "PASS: Manual simulation cleanup restored healthy configuration"
            } elseif ($current.version -ne $baseline.version -or $current.dispatch_target -ne "inventory-worker") {
                throw "Configuration changed outside this experiment; refusing to overwrite it."
            }
            if ($probe -and $probe.order_id -and $probe.task_id) {
                $stored = Invoke-RestMethod "$order/orders/$($probe.order_id)"
                if ($stored.status -ne "completed") {
                    Invoke-RestMethod -Method Put -Uri "$order/orders/$($probe.order_id)/dispatch" | Out-Null
                    $workerMetrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
                    Require ($workerMetrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+1(?:\.0+)?\s*$') "Unexpected worker queue; refusing to process another task."
                    $task = Invoke-RestMethod -Method Post -Uri "$worker/tasks/process-next"
                    Require ($task.task_id -eq $probe.task_id) "Unexpected worker task."
                }
                $done = Invoke-RestMethod "$order/orders/$($probe.order_id)"
                Require ($done.status -eq "completed") "Probe order did not complete."
                Write-Host "PASS: Test order completed after manual cleanup"
            }
            $cleanupOk = $true
        } catch {
            Write-Warning "Cleanup incomplete: $($_.Exception.Message). Inspect local simulation before rerunning."
        }
    }
}
Require $cleanupOk "F04 diagnosis acceptance failed cleanup."
Write-Host "ALL F04 LIVE DIAGNOSIS CHECKS PASSED"
