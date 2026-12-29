param(
    [string]$ExistingOrderId = "1339beca-41e5-443b-9f58-9161450f2df7",
    [switch]$SimulationOnly
)
$ErrorActionPreference = "Stop"
if (-not $SimulationOnly) {
    throw "Run only on an isolated idle local simulation; pass -SimulationOnly to acknowledge."
}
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
foreach ($route in @(
    '/incidents/{incident_id}/investigations',
    '/incidents/{incident_id}/investigations/{investigation_id}',
    '/incidents/{incident_id}/investigations/{investigation_id}/recovery-plan',
    '/incidents/{incident_id}/workflows/order-config-multi-agent/{coordinator_run_id}',
    '/recovery-plans/{plan_id}/verify-order-config',
    '/recovery-plans/{plan_id}/order-config-verifications'
)) {
    Require ($null -ne $routes.PSObject.Properties[$route]) "Restart Aegis Ops with unified routes: $route"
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

# Negative control: healthy evidence must not trigger any Agent or a recovery plan.
Write-Host "=== HEALTHY AUTO ROUTE ==="
$healthyIncident = Send-Json Post "$ops/incidents" @{affected_service="order-api"; summary="Investigate order service"}
$healthyBase = "$ops/incidents/$($healthyIncident.incident_id)/investigations"
$healthy = Invoke-RestMethod -Method Post -Uri $healthyBase -TimeoutSec 30
Require ($healthy.status -eq "manual_review" -and $healthy.route.target -eq "manual_review" -and $healthy.route.reason -eq "no_matching_signal") "Healthy state must route to manual review; inspect current metric windows."
Require ($healthy.dispatched -eq $false -and $null -eq $healthy.run_id -and $null -eq $healthy.confirmed -and $null -eq $healthy.recovery_plan_id) "Healthy state must not dispatch an Agent."
$healthyUrl = "$healthyBase/$($healthy.investigation_id)"
$healthyReplay = Invoke-RestMethod $healthyUrl
Require (($healthyReplay | ConvertTo-Json -Depth 30 -Compress) -eq ($healthy | ConvertTo-Json -Depth 30 -Compress)) "Manual review audit replay mismatch."
$denied = curl.exe -sS --max-time 10 -X POST -o NUL -w '%{http_code}' "$healthyUrl/recovery-plan"
Require ($LASTEXITCODE -eq 0 -and $denied -eq "409") "Manual review recovery must be rejected."
$current = Invoke-RestMethod $configUrl
Require ($current.version -eq $baseline.version -and $current.changed_at -eq $baseline.changed_at -and $current.dispatch_target -eq "inventory-worker") "Configuration changed before fault injection."
$pool = Invoke-RestMethod $poolUrl
Require ($pool.reserved -eq 0 -and $pool.active -eq 0 -and $pool.available -eq $pool.capacity) "Pool changed before fault injection."
Write-Host "PASS: Healthy auto route, no Agent, audit replay, recovery denied"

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
    $body = @{sku="SKU-ROUTED"; quantity=1} | ConvertTo-Json -Compress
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
    # Neutral incident text; the router must select F04 from current metrics.
    $incident = Send-Json Post "$ops/incidents" @{affected_service="order-api"; summary="Investigate order service"}
    $path = "$ops/incidents/$($incident.incident_id)/investigations"
    Write-Host "Running unified investigation with real DeepSeek sub-agents..."
    $investigation = Invoke-RestMethod -Method Post -Uri $path -TimeoutSec 240
    $investigation | ConvertTo-Json -Depth 20 | Write-Host
    Require ($investigation.route.target -eq "order_config_multi_agent" -and $investigation.route.reason -eq "configuration_error_signal") "Router did not choose F04 from metrics."
    Require ($investigation.route.candidates.Count -eq 1 -and $investigation.route.candidates[0] -eq "f04") "Unexpected route candidates."
    Require ($investigation.route.config_window.version -eq $fault.version -and $investigation.route.config_window.current_version_error_count -gt 0 -and $investigation.route.config_window.dispatch_config_valid -eq $false) "Routing snapshot lacks version-correlated evidence."
    Require ($investigation.route.pool_snapshot.reserved -eq 0 -and $investigation.route.pool_snapshot.available -gt 0) "Unexpected pool fault in routing snapshot."
    # Replay the saved trace before aborting a partial or failed investigation.
    # Diagnostic output only; never proceed to recovery unless confirmation passes.
    if ($investigation.run_id -and ($investigation.status -ne "completed" -or $investigation.confirmed -ne $true)) {
        try {
            $failedTraceUrl = "$ops/incidents/$($incident.incident_id)/workflows/order-config-multi-agent/$($investigation.run_id)"
            $failedTrace = Invoke-RestMethod $failedTraceUrl
            Write-Host "=== SAVED COORDINATOR FAILURE DIAGNOSTICS ==="
            $failedTrace.merge_issue | ConvertTo-Json -Depth 8 | Write-Host
            foreach ($outcome in @($failedTrace.coordinator.outcomes)) {
                [PSCustomObject]@{
                    role = $outcome.spec.role
                    completed = $outcome.completed
                    error_type = $outcome.error
                    run_status = $outcome.run.result.status
                } | ConvertTo-Json -Compress | Write-Host
            }
        } catch {
            Write-Warning "Coordinator diagnostic replay unavailable."
        }
    }
    Require ($investigation.incident_id -eq $incident.incident_id -and $investigation.dispatched -eq $true -and $investigation.status -eq "completed" -and $investigation.confirmed -eq $true) "Unified F04 investigation did not confirm the fault."
    Require ($investigation.investigation_id -and $investigation.run_id -and $investigation.investigation_id -ne $investigation.run_id -and $null -eq $investigation.recovery_plan_id -and $null -eq $investigation.failure_type) "Invalid investigation linkage."
    Write-Host "PASS: Automatic F04 route and confirmed Multi-Agent investigation"

    $investigationUrl = "$path/$($investigation.investigation_id)"
    $replay = Invoke-RestMethod $investigationUrl
    Require (($replay | ConvertTo-Json -Depth 30 -Compress) -eq ($investigation | ConvertTo-Json -Depth 30 -Compress)) "Unified audit replay mismatch."
    $traceUrl = "$ops/incidents/$($incident.incident_id)/workflows/order-config-multi-agent/$($investigation.run_id)"
    $trace = Invoke-RestMethod $traceUrl
    Require ($trace.coordinator_run_id -eq $investigation.run_id -and $trace.incident_id -eq $incident.incident_id -and $trace.status -eq "completed" -and $trace.confirmed -eq $true) "Coordinator trace mismatch."
    Require ($trace.verified_diagnosis.faulty_version -eq $fault.version -and $trace.verified_diagnosis.rollback_version -eq $baseline.version) "Verified versions do not match the experiment."
    Require ($trace.verified_diagnosis.current_version_error_count -gt 0 -and $trace.verified_diagnosis.log_error_count -gt 0) "Missing version-correlated evidence."
    Require ($null -eq $trace.merged_run.diagnosis.suggested_action -and $null -eq $trace.merge_issue -and $null -eq $trace.policy_report.reason) "Read-only investigation or policy verification failed."
    $outcomes = @($trace.coordinator.outcomes)
    Require ($outcomes.Count -eq 2 -and (($outcomes.spec.role | Sort-Object) -join ',') -eq 'change_agent,metrics_agent') "Unexpected sub-agent roles."
    $ids = @($trace.merged_run.diagnosis.evidence_call_ids)
    Require ($ids.Count -eq 4 -and @($ids | Sort-Object -Unique).Count -eq 4) "Merged evidence is incomplete."
    foreach ($outcome in $outcomes) {
        Require ($outcome.completed -and $outcome.task.parent_run_id -eq $trace.coordinator_run_id) "Child agent trace mismatch."
        foreach ($call in $outcome.run.result.tool_calls) {
            Require ($ids -contains "$($outcome.run.agent_run_id):$($call.call_id)") "Evidence provenance mismatch."
        }
    }
    $current = Invoke-RestMethod $configUrl
    Require ($current.version -eq $fault.version -and $current.changed_at -eq $fault.changed_at -and $current.dispatch_target -eq "unavailable-worker") "Investigation must not mutate configuration."
    Write-Host "PASS: Unified audit, coordinator trace and evidence provenance"

    # Stop retries before authorizing rollback; never dispatch during recovery.
    Stop-Job $job
    Remove-Job $job -Force
    $job = $null
    $plan = Invoke-RestMethod -Method Post -Uri "$investigationUrl/recovery-plan"
    Require ($plan.plan_id -and $plan.incident_id -eq $incident.incident_id -and $plan.status -eq "pending_approval" -and $plan.action -eq "rollback_order_config") "Expected a pending F04 plan."
    $samePlan = Invoke-RestMethod -Method Post -Uri "$investigationUrl/recovery-plan"
    Require ($samePlan.plan_id -eq $plan.plan_id -and $samePlan.status -eq "pending_approval") "Unified recovery proposal must be idempotent."
    Write-Host "PASS: Unified recovery plan created and repeated proposal reused plan"
    $planUrl = "$ops/recovery-plans/$($plan.plan_id)"
    $blocked = curl.exe -sS --max-time 10 -X POST -o NUL -w '%{http_code}' "$planUrl/execute"
    Require ($LASTEXITCODE -eq 0 -and $blocked -eq "409") "Unapproved recovery was not blocked."
    Write-Host "PASS: Unapproved F04 recovery blocked"
    $plan | ConvertTo-Json -Depth 8 | Write-Host
    Write-Host "Fault version $($fault.version); restore historical version $($baseline.version) as a new revision."
    $deadline = ([DateTimeOffset]$trace.verified_diagnosis.verified_at).AddSeconds(120)
    $remaining = [int][Math]::Floor(($deadline - [DateTimeOffset]::UtcNow).TotalSeconds)
    Require ($remaining -gt 0) "Evidence expired before approval; rerun the investigation."
    $answer = Read-Host "Type APPROVE now to authorize this local simulation rollback ($remaining seconds remaining)"
    Require ($answer -ceq "APPROVE") "Human approval not granted."
    Require ([DateTimeOffset]::UtcNow -lt $deadline) "Evidence expired while waiting; no approval sent."
    $approved = Invoke-RestMethod -Method Post -Uri "$planUrl/approve"
    Require ($approved.status -eq "approved") "F04 approval failed."
    Write-Host "PASS: F04 recovery approved"
    Require ([DateTimeOffset]::UtcNow -lt $deadline) "Evidence expired after approval; no execution sent."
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
    $finalReplay = Invoke-RestMethod $investigationUrl
    Require (($finalReplay | ConvertTo-Json -Depth 30 -Compress) -eq ($investigation | ConvertTo-Json -Depth 30 -Compress)) "Historical investigation changed during recovery."
    Write-Host "PASS: Investigation snapshot remained immutable after recovery"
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
Write-Host "ALL ROUTED RECOVERY CHECKS PASSED"
