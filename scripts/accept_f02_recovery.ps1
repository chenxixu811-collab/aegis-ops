param(
    [string]$ExistingOrderId = "1339beca-41e5-443b-9f58-9161450f2df7"
)
$ErrorActionPreference = "Stop"
$ops = "http://127.0.0.1:8000"
$order = "http://127.0.0.1:8002"
$worker = "http://127.0.0.1:8001"
$poolUrl = "$order/simulation/connection-pool"
$knownOrder = "$order/orders/$ExistingOrderId"

function Send-Json($Method, $Uri, $Payload) {
    Invoke-RestMethod -Method $Method -Uri $Uri -ContentType "application/json" -Body ($Payload | ConvertTo-Json -Compress)
}
function Require($Condition, $Message) {
    if (-not $Condition) { throw $Message }
}

# Run only against the isolated local simulation, with an empty worker queue.
$routes = (Invoke-RestMethod "$ops/openapi.json").paths
Require ($null -ne $routes.PSObject.Properties['/recovery-plans/{plan_id}/verify-order']) "Restart Ops with the new code."
$orderRoutes = (Invoke-RestMethod "$order/openapi.json").paths
Require ($null -ne $orderRoutes.PSObject.Properties['/simulation/connection-pool/recovery']) "Restart Order API with the new code."
$pool = Invoke-RestMethod $poolUrl
Require ($pool.active -eq 0 -and $pool.reserved -eq 0 -and $pool.available -eq $pool.capacity) "Pool must be idle and healthy."
$old = Invoke-RestMethod $knownOrder
Require ($old.status -eq "completed") "Existing completed order required."
$metrics = (Invoke-WebRequest -UseBasicParsing "$worker/metrics").Content
Require ($metrics -match '(?m)^aegis_pending_tasks\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker queue must be empty."
Require ($metrics -match '(?m)^aegis_worker_consumption_paused\{service="inventory-worker"\}\s+0(?:\.0+)?\s*$') "Worker must be unpaused."

# Allow any samples from the previous process to leave the rolling window.
Write-Host "Warming up Prometheus for 65 seconds..."
Start-Sleep -Seconds 65
$job = $null
$injected = $false
$restored = $false
try {
    $injected = $true
    $fault = Send-Json Put "$poolUrl/reserved-slots" @{reserved_slots = [int]$pool.capacity}
    Require ($fault.available -eq 0) "Fault was not injected."
    $code = curl.exe -sS -o NUL -w "%{http_code}" $knownOrder
    Require ($code -eq "503") "Expected HTTP 503."
    Write-Host "PASS: Fault injected"
    # Generate regular fault evidence until the approved operation completes.
    $job = Start-Job -ArgumentList $knownOrder -ScriptBlock {
        param($url)
        while ($true) {
            curl.exe -s -o NUL $url
            Start-Sleep -Seconds 2
        }
    }
    Start-Sleep -Seconds 12
    $incident = Send-Json Post "$ops/incidents" @{
        affected_service = "order-api"
        summary = "Investigate suspected database connection pool exhaustion"
    }
    $base = "$ops/incidents/$($incident.incident_id)/workflows/order-agent"
    $trace = Invoke-RestMethod -Method Post -Uri $base
    Require ($trace.confirmed -eq $true -and $null -ne $trace.verified_diagnosis) "F02 diagnosis was not confirmed."
    $plan = Invoke-RestMethod -Method Post -Uri "$base/$($trace.agent_run_id)/recovery-plan"
    $plan | ConvertTo-Json -Depth 8 | Write-Host
    Require ($plan.status -eq "pending_approval" -and $plan.action -eq "release_order_pool_reservations") "Expected pending_approval F02 plan; got status=$($plan.status), action=$($plan.action)."
    Require (-not [string]::IsNullOrWhiteSpace($plan.plan_id)) "Recovery plan ID is missing."
    $planUrl = "$ops/recovery-plans/$($plan.plan_id)"
    Write-Host "PASS: F02 plan pending approval"
    # Execution before approval must fail.
    $denied = $false
    try {
        Invoke-RestMethod -Method Post -Uri "$planUrl/execute" | Out-Null
    } catch {
        if ($_.Exception.Response -and [int]$_.Exception.Response.StatusCode -eq 409) { $denied = $true } else { throw }
    }
    Require $denied "Unapproved execution was not rejected."
    Write-Host "PASS: Unapproved recovery blocked"
    # Evidence freshness is measured from server verification, not from the prompt.
    $verifiedAt = [DateTimeOffset]$trace.verified_diagnosis.verified_at
    $deadline = $verifiedAt.AddSeconds(120)
    $remaining = [int][Math]::Floor(($deadline - [DateTimeOffset]::UtcNow).TotalSeconds)
    Require ($remaining -gt 0) "F02 evidence already expired; rerun the investigation."
    Write-Host "Evidence approval deadline (UTC): $($deadline.UtcDateTime.ToString('yyyy-MM-dd HH:mm:ss'))"
    $approval = Read-Host "Type APPROVE now to authorize this simulation-only recovery ($remaining seconds remaining)"
    Require ($approval -ceq "APPROVE") "Approval declined."
    Require ([DateTimeOffset]::UtcNow -lt $deadline) "F02 evidence expired while waiting for approval. No approval sent; rerun the script."
    $approved = Invoke-RestMethod -Method Post -Uri "$planUrl/approve"
    Require ($approved.status -eq "approved") "Approval failed."
    Require ([DateTimeOffset]::UtcNow -lt $deadline) "F02 evidence expired after approval. No execution sent; rerun the script."
    $executed = Invoke-RestMethod -Method Post -Uri "$planUrl/execute"
    Require ($executed.status -eq "executed") "Recovery execution failed."
    $after = Invoke-RestMethod $poolUrl
    Require ($after.reserved -eq 0 -and $after.available -gt 0) "Pool reservations were not released."
    $restored = $true
    Write-Host "PASS: Approved recovery executed"
} finally {
    if ($job) {
        Stop-Job $job -ErrorAction SilentlyContinue
        Remove-Job $job -Force -ErrorAction SilentlyContinue
    }
    if ($injected -and -not $restored) {
        # Safety cleanup only. Never report a manual reset as successful agent recovery.
        try {
            Send-Json Put "$poolUrl/reserved-slots" @{reserved_slots = 0} | Out-Null
            Write-Warning "Manual simulation cleanup performed; acceptance did NOT pass."
        } catch { Write-Warning "Cleanup failed; inspect the local simulation pool immediately." }
    }
}

$old = Invoke-RestMethod $knownOrder
Require ($old.status -eq "completed") "Existing order is not readable."
Write-Host "PASS: Existing order readable"
$new = Send-Json Post "$order/orders" @{sku = "SKU-F02-RECOVERY"; quantity = 1}
Require ($new.status -eq "pending") "New order not pending."
$task = Invoke-RestMethod -Method Post -Uri "$worker/tasks/process-next"
Require ($task.task_id -eq $new.task_id) "Unexpected task processed."
$completed = Invoke-RestMethod "$order/orders/$($new.order_id)"
Require ($completed.status -eq "completed") "New order did not complete."
Write-Host "PASS: New order completed"

# Exclude the pre-recovery error samples and require new successful traffic.
Write-Host "Waiting 65 seconds for a fully post-recovery metric window..."
Start-Sleep -Seconds 65
for ($attempt = 0; $attempt -lt 5; $attempt++) {
    Invoke-RestMethod $knownOrder | Out-Null
    Invoke-RestMethod "$order/orders/$($new.order_id)" | Out-Null
    Start-Sleep -Seconds 7
    $verification = Invoke-RestMethod -Method Post -Uri "$planUrl/verify-order"
    if ($verification.outcome -eq "recovered") { break }
    if ($verification.outcome -eq "not_recovered") { throw "Post-recovery metrics are unhealthy." }
}
$verification | ConvertTo-Json -Depth 10 | Write-Host
Require ($verification.outcome -eq "recovered") "Recovery was not independently verified."
$history = @(Invoke-RestMethod "$planUrl/order-verifications")
Require ($history.Count -gt 0) "Verification history missing."
$replayed = Invoke-RestMethod "$base/$($trace.agent_run_id)"
Require ($replayed.confirmed -eq $true) "Trace replay failed."
Write-Host "PASS: Post-recovery metrics and trace history"
Write-Host "ALL F02 RECOVERY CHECKS PASSED"
