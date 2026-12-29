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

function Investigate($summary, $expectedConfirmed) {
    $incident = Send-Json Post "$ops/incidents" @{affected_service="order-api"; summary=$summary}
    $path = "$ops/incidents/$($incident.incident_id)/workflows/order-config-multi-agent"
    $trace = Invoke-RestMethod -Method Post -Uri $path -TimeoutSec 240
    $trace | ConvertTo-Json -Depth 30 | Write-Host
    Require ($trace.status -eq "completed") "Both sub-agents must complete. Inspect outcomes in the trace."
    Require ($trace.confirmed -eq $expectedConfirmed) "Unexpected verification result. Inspect evidence timestamps and tool results."
    $outcomes = @($trace.coordinator.outcomes)
    Require ($outcomes.Count -eq 2) "Expected exactly two sub-agents."
    $expected = @{
        metrics_agent = @("read_order_config_metrics", "read_connection_pool")
        change_agent = @("read_order_config_history", "analyze_service_logs")
    }
    Require ((@($outcomes | ForEach-Object {$_.spec.role} | Sort-Object) -join ',') -eq 'change_agent,metrics_agent') "Unexpected roles."
    foreach ($outcome in $outcomes) {
        Require ($outcome.completed -and $outcome.task.parent_run_id -eq $trace.coordinator_run_id) "Child lifecycle or parent ID mismatch."
        $role = $outcome.spec.role
        $calls = @($outcome.run.result.tool_calls)
        Require ($calls.Count -eq 2 -and (($calls.name | Sort-Object) -join ',') -eq (($expected[$role] | Sort-Object) -join ',')) "Tool scope mismatch: $role"
        Require ($null -eq $outcome.run.result.diagnosis.suggested_action) "Unexpected recovery proposal: $role"
        Require (@($outcome.run.result.tool_results | Where-Object {$null -ne $_.error}).Count -eq 0) "Tool failure: $role"
    }
    $ids = @($trace.merged_run.diagnosis.evidence_call_ids)
    Require ($ids.Count -eq 4 -and @($ids | Sort-Object -Unique).Count -eq 4) "Missing or duplicate merged evidence IDs."
    foreach ($outcome in $outcomes) {
        foreach ($call in $outcome.run.result.tool_calls) {
            Require ($ids -contains "$($outcome.run.agent_run_id):$($call.call_id)") "Evidence provenance mismatch."
        }
    }
    $replay = Invoke-RestMethod "$path/$($trace.coordinator_run_id)"
    Require (($replay | ConvertTo-Json -Depth 30 -Compress) -eq ($trace | ConvertTo-Json -Depth 30 -Compress)) "Persisted trace replay mismatch."
    Write-Host "PASS: Scoped sub-agent investigation and persisted trace replay"
    return $trace
}

# Run only against the isolated, idle local business simulation.
$routes = (Invoke-RestMethod "$ops/openapi.json").paths
Require ($null -ne $routes.PSObject.Properties['/incidents/{incident_id}/workflows/order-config-multi-agent']) "Restart Aegis Ops with Multi-Agent routes."
$baseline = Invoke-RestMethod $configUrl
Require ($baseline.dispatch_target -eq "inventory-worker") "Configuration must initially be healthy."
$pool = Invoke-RestMethod $poolUrl
Require ($pool.reserved -eq 0 -and $pool.active -eq 0 -and $pool.available -eq $pool.capacity) "Pool must be healthy and idle."
$known = Invoke-RestMethod "$order/orders/$ExistingOrderId"
Require ($known.status -eq "completed") "Expected an existing completed order. Pass -ExistingOrderId if needed."
$workerMetrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
Require ($workerMetrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker queue must be empty."
Require ($workerMetrics -match '(?m)^aegis_worker_consumption_paused\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker must be unpaused."
docker info --format "{{.ServerVersion}}" | Out-Null
Require ($LASTEXITCODE -eq 0) "Docker is not accessible."

Write-Host "Waiting 65 seconds for clean Prometheus and log windows..."
Start-Sleep -Seconds 65
Invoke-RestMethod "$order/orders/$ExistingOrderId" | Out-Null
Start-Sleep -Seconds 7
Write-Host "=== HEALTHY MULTI-AGENT INVESTIGATION ==="
$healthy = Investigate "Investigate suspected order dispatch configuration fault" $false
Require ($null -eq $healthy.verified_diagnosis) "Healthy state must not have a verified fault."
Require ((Invoke-RestMethod $configUrl).version -eq $baseline.version) "Healthy investigation changed configuration."
Write-Host "PASS: Healthy investigation did not confirm a fault"

$job = $null
$probe = $null
$faultAttempted = $false
$cleanupOk = $false
try {
    $faultAttempted = $true
    $fault = Send-Json Put $configUrl @{dispatch_target="unavailable-worker"; expected_version=[int]$baseline.version}
    Require ($fault.version -eq $baseline.version + 1 -and $fault.dispatch_target -eq "unavailable-worker") "F04 injection failed."
    Start-Sleep -Seconds 7
    $body = @{sku="SKU-F04-MULTI-ACCEPT"; quantity=1} | ConvertTo-Json -Compress
    $raw = @($body | curl.exe -sS --max-time 10 -X POST -H "Content-Type: application/json" --data-binary "@-" -w "`n%{http_code}" "$order/orders")
    Require ($LASTEXITCODE -eq 0 -and $raw.Count -ge 2) "Order probe HTTP request failed."
    $response = ($raw[0..($raw.Count-2)] -join "`n") | ConvertFrom-Json
    $probe = if ($response.detail -and $response.detail.order_id) { $response.detail } else { $response }
    Require ($raw[-1] -eq "503" -and $probe.code -eq "invalid_dispatch_target" -and $probe.config_version -eq $fault.version) "Expected version-tagged HTTP 503."
    Require ($probe.order_id -and $probe.task_id) "Test order identifiers are missing."
    Require ((Invoke-RestMethod "$order/orders/$($probe.order_id)").status -eq "pending") "Fault order must stay pending."
    Write-Host "PASS: F04 configuration fault injected"

    # Keep version-correlated evidence fresh without creating additional orders.
    $retryUrl = "$order/orders/$($probe.order_id)/dispatch"
    $job = Start-Job -ArgumentList $retryUrl -ScriptBlock {
        param($url)
        while ($true) {
            curl.exe -s --max-time 5 -X PUT -o NUL $url
            Start-Sleep -Seconds 2
        }
    }
    Start-Sleep -Seconds 18
    Write-Host "=== FAULT MULTI-AGENT INVESTIGATION ==="
    $trace = Investigate "Investigate suspected order dispatch configuration fault" $true
    Require ($trace.verified_diagnosis.faulty_version -eq $fault.version -and $trace.verified_diagnosis.rollback_version -eq $baseline.version) "Verified versions do not match the experiment."
    Require ($trace.verified_diagnosis.current_version_error_count -gt 0 -and $trace.verified_diagnosis.log_error_count -gt 0) "Missing version-correlated evidence."
    $current = Invoke-RestMethod $configUrl
    Require ($current.version -eq $fault.version -and $current.dispatch_target -eq "unavailable-worker") "Investigation must not modify configuration."
    Write-Host "PASS: Real Multi-Agent F04 root cause confirmed"
} finally {
    if ($job) {
        Stop-Job $job -ErrorAction SilentlyContinue
        Remove-Job $job -Force -ErrorAction SilentlyContinue
    }
    if ($faultAttempted) {
        try {
            $current = Invoke-RestMethod $configUrl
            if ($current.version -eq $baseline.version + 1 -and $current.dispatch_target -eq "unavailable-worker") {
                $restored = Send-Json Put $configUrl @{dispatch_target="inventory-worker"; expected_version=[int]$current.version}
                Require ($restored.dispatch_target -eq "inventory-worker" -and $restored.version -eq $current.version + 1) "Manual configuration restoration failed."
                Write-Host "PASS: Manual simulation cleanup restored configuration"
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
                Require ((Invoke-RestMethod "$order/orders/$($probe.order_id)").status -eq "completed") "Probe order did not complete."
                Write-Host "PASS: Probe order completed after manual cleanup"
            }
            $cleanupOk = $true
        } catch {
            Write-Warning "Cleanup incomplete: $($_.Exception.Message). Inspect the local simulation before rerunning."
        }
    }
}
Require $cleanupOk "Multi-Agent acceptance failed cleanup."
Write-Host "ALL F04 LIVE MULTI-AGENT CHECKS PASSED"
