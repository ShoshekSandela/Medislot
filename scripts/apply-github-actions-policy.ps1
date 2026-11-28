[CmdletBinding()]
param(
    [string]$RoleName = "MediSlot-GitHubActions-Role",
    [string]$PolicyName = "MediSlot-GitHubActions-RolePolicy",
    [string]$Region = "ap-southeast-2"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$PolicyPath = Join-Path $ProjectRoot "iam/github-actions-deployment-policy.json"

if (-not (Test-Path $PolicyPath)) {
    throw "Policy file not found: $PolicyPath"
}

# Validate the policy locally and make sure the CloudWatch alarm permission is present.
try {
    $policy = Get-Content -Raw -Path $PolicyPath | ConvertFrom-Json
}
catch {
    throw "Invalid JSON in $PolicyPath. $($_.Exception.Message)"
}

$putAlarmStatement = @($policy.Statement | Where-Object {
    $_.Sid -eq "AllowMediSlotCloudWatchPutMetricAlarm"
})
if ($putAlarmStatement.Count -ne 1 -or
    $putAlarmStatement[0].Effect -ne "Allow" -or
    $putAlarmStatement[0].Resource -ne "*" -or
    @($putAlarmStatement[0].Action) -notcontains "cloudwatch:PutMetricAlarm") {
    throw "Policy must contain AllowMediSlotCloudWatchPutMetricAlarm allowing cloudwatch:PutMetricAlarm."
}

# Confirm the caller is using the intended AWS account.
$identityRaw = aws sts get-caller-identity --output json --region $Region
if ($LASTEXITCODE -ne 0) {
    throw "Unable to identify the active AWS CLI identity. Check your AWS credentials."
}
$identity = $identityRaw | ConvertFrom-Json
if ($identity.Account -ne "292341339141") {
    throw "Wrong AWS account. Expected 292341339141, got $($identity.Account)."
}

Write-Host "Applying deployment policy to '$RoleName'..." -ForegroundColor Cyan
aws iam put-role-policy `
    --role-name $RoleName `
    --policy-name $PolicyName `
    --policy-document "file://$PolicyPath" `
    --region $Region

if ($LASTEXITCODE -ne 0) {
    throw "AWS rejected the policy update. The active CLI identity must be allowed to perform iam:PutRolePolicy on $RoleName."
}

Write-Host "Verifying the policy saved on the IAM role..." -ForegroundColor Cyan
$rolePolicyRaw = aws iam get-role-policy `
    --role-name $RoleName `
    --policy-name $PolicyName `
    --region $Region `
    --output json

if ($LASTEXITCODE -ne 0) {
    throw "Policy update was submitted, but AWS could not read it back."
}
$rolePolicy = $rolePolicyRaw | ConvertFrom-Json
$verifiedStatement = @($rolePolicy.PolicyDocument.Statement | Where-Object {
    $_.Sid -eq "AllowMediSlotCloudWatchPutMetricAlarm"
})
if ($verifiedStatement.Count -ne 1 -or
    @($verifiedStatement[0].Action) -notcontains "cloudwatch:PutMetricAlarm" -or
    $verifiedStatement[0].Resource -ne "*") {
    throw "The saved IAM role policy does not contain the required CloudWatch permission."
}

Write-Host "SUCCESS: $PolicyName is attached to $RoleName." -ForegroundColor Green
Write-Host "cloudwatch:PutMetricAlarm is allowed by the saved identity policy." -ForegroundColor Green
Write-Host "Next: rerun the failed CloudFormation deployment in GitHub Actions." -ForegroundColor Yellow
