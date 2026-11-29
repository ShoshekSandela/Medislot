[CmdletBinding()]
param(
    [string]$RoleName = "MediSlot-GitHubActions-Role",
    [string]$PolicyName = "MediSlot-GitHubActions-RolePolicy",
    [string]$Region = "ap-southeast-2",
    [string]$ExpectedAccount = "292341339141"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$PolicyPath = Join-Path $ProjectRoot "iam/github-actions-deployment-policy.json"

function Invoke-Aws {
    param([string[]]$Arguments)
    $output = & aws @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw "AWS CLI command failed: aws $($Arguments -join ' ')`n$output"
    }
    return ($output | Out-String).Trim()
}

if (-not (Test-Path -LiteralPath $PolicyPath)) {
    throw "Policy file not found: $PolicyPath"
}

try {
    $policy = Get-Content -Raw -LiteralPath $PolicyPath | ConvertFrom-Json
}
catch {
    throw "Invalid JSON in $PolicyPath. $($_.Exception.Message)"
}

if ($policy.Version -ne "2012-10-17" -or $null -eq $policy.Statement) {
    throw "Policy must contain Version 2012-10-17 and a Statement array."
}

$putAlarmStatement = @($policy.Statement | Where-Object {
    $_.Sid -eq "AllowMediSlotCloudWatchPutMetricAlarm"
})
if ($putAlarmStatement.Count -ne 1 -or
    $putAlarmStatement[0].Effect -ne "Allow" -or
    $putAlarmStatement[0].Resource -ne "*" -or
    @($putAlarmStatement[0].Action) -notcontains "cloudwatch:PutMetricAlarm") {
    throw "Policy must contain one AllowMediSlotCloudWatchPutMetricAlarm statement allowing cloudwatch:PutMetricAlarm on Resource '*'."
}

$identity = Invoke-Aws -Arguments @("sts", "get-caller-identity", "--output", "json", "--region", $Region) | ConvertFrom-Json
if ($identity.Account -ne $ExpectedAccount) {
    throw "Wrong AWS account. Expected $ExpectedAccount, got $($identity.Account)."
}

Write-Host "Applying $PolicyName to $RoleName in account $ExpectedAccount..." -ForegroundColor Cyan
# AWS CLI accepts a file:// URI; resolve the absolute path to avoid working-directory issues.
$absolutePolicyPath = (Resolve-Path -LiteralPath $PolicyPath).Path
Invoke-Aws -Arguments @(
    "iam", "put-role-policy",
    "--role-name", $RoleName,
    "--policy-name", $PolicyName,
    "--policy-document", "file://$absolutePolicyPath",
    "--region", $Region
) | Out-Null

Write-Host "Reading the saved inline policy back from IAM..." -ForegroundColor Cyan
$saved = Invoke-Aws -Arguments @(
    "iam", "get-role-policy",
    "--role-name", $RoleName,
    "--policy-name", $PolicyName,
    "--region", $Region,
    "--output", "json"
) | ConvertFrom-Json

$savedStatement = @($saved.PolicyDocument.Statement | Where-Object {
    $_.Sid -eq "AllowMediSlotCloudWatchPutMetricAlarm"
})
if ($savedStatement.Count -ne 1 -or
    $savedStatement[0].Effect -ne "Allow" -or
    @($savedStatement[0].Action) -notcontains "cloudwatch:PutMetricAlarm" -or
    $savedStatement[0].Resource -ne "*") {
    throw "The saved inline policy does not contain the required PutMetricAlarm Allow statement."
}

Write-Host "Simulating the exact failed alarm and related MediSlot alarms..." -ForegroundColor Cyan
$alarmNames = @(
    "medislot-dev-dlq-notifications",
    "medislot-dev-dlq-waitlist",
    "medislot-dev-api-5xx-rate",
    "medislot-dev-appointment-error-rate"
)

foreach ($alarmName in $alarmNames) {
    $alarmArn = "arn:aws:cloudwatch:$Region`:$ExpectedAccount`:alarm:$alarmName"
    $simulation = Invoke-Aws -Arguments @(
        "iam", "simulate-principal-policy",
        "--policy-source-arn", "arn:aws:iam::$ExpectedAccount`:role/$RoleName",
        "--action-names", "cloudwatch:PutMetricAlarm",
        "--resource-arns", $alarmArn,
        "--region", $Region,
        "--output", "json"
    ) | ConvertFrom-Json

    $result = $simulation.EvaluationResults[0]
    $decision = $result.EvalDecision
    Write-Host "$alarmName : $decision"
    if ($decision -ne "allowed") {
        $detail = $result | ConvertTo-Json -Depth 10
        throw "PutMetricAlarm is not effectively allowed for $alarmName (EvalDecision=$decision). Check permissions boundary, Organizations SCP, and explicit denies.`n$detail"
    }
}

Write-Host "SUCCESS: IAM saved the policy and PutMetricAlarm is allowed for the Notification DLQ and related alarms." -ForegroundColor Green
Write-Host "Now rerun the failed GitHub Actions deployment." -ForegroundColor Yellow
Write-Host "If the workflow still gets AccessDenied, confirm AWS_ROLE_ARN points to arn:aws:iam::$ExpectedAccount`:role/$RoleName and check any SCP/permissions boundary." -ForegroundColor Yellow
