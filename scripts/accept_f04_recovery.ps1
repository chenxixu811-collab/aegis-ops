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
foreach ($route in @('/incidents/{incident_id}/workflows/order-config-agent/{agent_run_id}/recovery-plan', '/recovery-plans/{plan_id}/verify-order-config', '/recovery-plans/{plan_id}/order-config-verifications')) {
    Require ($null -ne $routes.PSObject.Properties[$route]) "Restart Aegis Ops with full F04 routes."
}
$orderRoutes = (Invoke-RestMethod "$order/openapi.json").paths
Require ($null -ne $orderRoutes.PSObject.Properties['/simulation/config/rollback']) "Restart Order API with the F04 rollback route."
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
$fault = $null
$acceptancePassed = $false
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

    # Stop retries before authorizing rollback; never dispatch during recovery.
    Stop-Job $job
    Remove-Job $job -Force
    $job = $null
    $plan = Invoke-RestMethod -Method Post -Uri "$path/$($trace.agent_run_id)/recovery-plan"
    Require ($plan.status -eq "pending_approval" -and $plan.action -eq "rollback_order_config") "Expected a pending F04 plan."
    Write-Host "PASS: F04 recovery plan created"
    $planUrl = "$ops/recovery-plans/$($plan.plan_id)"
    $blocked = curl.exe -sS --max-time 10 -X POST -o NUL -w '%{http_code}' "$planUrl/execute"
    Require ($LASTEXITCODE -eq 0 -and $blocked -eq "409") "Unapproved recovery was not blocked."
    Write-Host "PASS: Unapproved F04 recovery blocked"
    $plan | ConvertTo-Json -Depth 8 | Write-Host
    Write-Host "Fault version $($fault.version); restore historical version $($baseline.version) as a new revision."
    $answer = Read-Host "Type APPROVE to authorize this local simulation rollback now (within 120s of diagnosis)"
    Require ($answer -ceq "APPROVE") "Human approval not granted."
    $approved = Invoke-RestMethod -Method Post -Uri "$planUrl/approve"
    Require ($approved.status -eq "approved") "F04 approval failed."
    Write-Host "PASS: F04 recovery approved"
    $executed = Invoke-RestMethod -Method Post -Uri "$planUrl/execute"
    Require ($executed.status -eq "executed") "F04 execution was not confirmed."
    $restored = Invoke-RestMethod $configUrl
    Require ($restored.version -eq $fault.version + 1 -and $restored.dispatch_target -eq "inventory-worker") "Rollback did not create the expected healthy version."
    Write-Host "PASS: Controlled F04 rollback executed"

    # Keep all recovery-verification observations strictly after execution.
    Write-Host "Waiting 65 seconds for post-execution observation windows..."
    Start-Sleep -Seconds 65
    $workerMetrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
    Require ($workerMetrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker queue changed before test dispatch."
    $retried = Invoke-RestMethod -Method Put -Uri $retryUrl
    Require ($retried.order_id -eq $probe.order_id -and $retried.task_id -eq $probe.task_id) "Test order identity changed after recovery."
    $workerMetrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
    Require ($workerMetrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+1(?:\.0+)?\s*$') "Unexpected queue; refusing to process another task."
    $task = Invoke-RestMethod -Method Post -Uri "$worker/tasks/process-next"
    Require ($task.task_id -eq $probe.task_id) "Unexpected worker task."
    $done = Invoke-RestMethod "$order/orders/$($probe.order_id)"
    Require ($done.status -eq "completed") "Test order did not complete."
    Write-Host "PASS: Original test order completed after controlled rollback"
    Start-Sleep -Seconds 7
    $verified = Invoke-RestMethod -Method Post -Uri "$planUrl/verify-order-config" -TimeoutSec 60
    $verified | ConvertTo-Json -Depth 20 | Write-Host
    Require ($verified.outcome -eq "recovered" -and $verified.history_matches -eq $true -and $verified.dispatch_success_count -gt 0) "F04 independent recovery verification did not pass."
    Require ($verified.expected_version -eq $restored.version -and $verified.observed_version -eq $restored.version) "Verified version mismatch."
    Write-Host "PASS: Independent F04 recovery verified"
    $records = Invoke-RestMethod "$planUrl/order-config-verifications"
    Require ($records.Count -ge 1 -and $records[-1].outcome -eq "recovered" -and $records[-1].execution_run_id -eq $verified.execution_run_id) "F04 verification history not persisted."
    Write-Host "PASS: Verification history persisted"
    $acceptancePassed = $true
} finally {
    if ($job) {
        Stop-Job $job -ErrorAction SilentlyContinue
        Remove-Job $job -Force -ErrorAction SilentlyContinue
    }
    if ($faultAttempted) {
        try {
            $current = Invoke-RestMethod $configUrl
            # Manual test cleanup only; never overwrite an unrelated later revision.
            if ($fault -and $current.version -eq $fault.version -and $current.changed_at -eq $fault.changed_at -and $current.dispatch_target -eq "unavailable-worker") {
                $restored = Send-Json Put "$configUrl/rollback" @{expected_version=[int]$fault.version; expected_changed_at=$fault.changed_at; rollback_version=[int]$baseline.version; rollback_changed_at=$baseline.changed_at}
                Require ($restored.dispatch_target -eq "inventory-worker" -and $restored.version -eq $fault.version + 1) "Manual config restoration failed."
                Write-Warning "Manual simulation cleanup performed; recovery acceptance did NOT pass."
            } elseif (-not (($current.version -eq $baseline.version -and $current.changed_at -eq $baseline.changed_at -and $current.dispatch_target -eq "inventory-worker") -or ($fault -and $current.version -eq $fault.version + 1 -and $current.dispatch_target -eq "inventory-worker"))) {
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
                Write-Host "Cleanup: test order is completed"
            }
            $cleanupOk = $true
        } catch {
            Write-Warning "Cleanup incomplete: $($_.Exception.Message). Inspect local simulation before rerunning."
        }
    }
}
Require $cleanupOk "F04 recovery acceptance failed cleanup."
Require $acceptancePassed "F04 recovery acceptance did not pass."
Write-Host "ALL F04 LIVE RECOVERY CHECKS PASSED"
