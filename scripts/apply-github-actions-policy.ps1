[CmdletBinding()]
param(
    [string]$Region = "ap-southeast-2",
    [string]$ExpectedAccount = "781367205551"
)

$ErrorActionPreference = "Stop"
Write-Host "This legacy script is disabled because it creates an oversized inline IAM policy." -ForegroundColor Yellow
Write-Host "MediSlot IAM permissions are now managed through CloudFormation customer-managed policies." -ForegroundColor Cyan
Write-Host "Run the one-time bootstrap from the repository root using an AWS administrator identity:" -ForegroundColor Cyan
Write-Host "  `$env:AWS_ACCOUNT_ID = '$ExpectedAccount'"
Write-Host "  `$env:AWS_REGION = '$Region'"
Write-Host "  bash scripts/bootstrap-cloudformation-execution-role.sh"
throw "Do not apply the legacy inline policy. Use cloudformation/deployment-execution-role-stack.json instead."
