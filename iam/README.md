# MediSlot deployment IAM permissions

MediSlot deployment permissions are managed as CloudFormation resources. Do not
paste the old large deployment policy into an IAM inline-policy editor.

## Source of truth

`cloudformation/deployment-execution-role-stack.json` creates:

- Four customer-managed policies attached to
  `medislot-cloudformation-execution-role`:
  - `ExecPolicyNetworkCompute`
  - `ExecPolicyDataStores`
  - `ExecPolicyServerlessMessaging`
  - `ExecPolicyIdentity`
- Two customer-managed policies attached to the existing
  `MediSlot-GitHubActions-Role`:
  - `GitHubActionsDeployPolicy`
  - `GitHubActionsPassCloudFormationRole`

The template uses `${AWS::AccountId}` through CloudFormation `Fn::Sub`, so
account-specific ARNs resolve to the account in which the bootstrap stack runs.

## One-time bootstrap

The GitHub OIDC role must already exist, and the GitHub Actions OIDC provider
must already be configured in IAM. Run the bootstrap using an administrator
identity in account `781367205551`:

```bash
aws sts get-caller-identity
export AWS_ACCOUNT_ID=781367205551
export AWS_REGION=ap-southeast-2
bash scripts/bootstrap-cloudformation-execution-role.sh
```

The script validates the active account, deploys the bootstrap stack, checks
representative permissions, and removes the two legacy inline policies if they
exist. It does not delete or recreate the GitHub OIDC role.

## Normal deployments

After bootstrap, GitHub Actions assumes `MediSlot-GitHubActions-Role`. Every
CloudFormation deployment uses
`arn:aws:iam::781367205551:role/medislot-cloudformation-execution-role`.

If a new AWS resource type is added, update the appropriate `ExecPolicy*`
managed policy in the bootstrap template and add a representative permission
check to `scripts/verify-cfn-execution-role.sh`. Re-run the bootstrap as an
administrator to apply the policy changes.

## Important

- Do not recreate `MediSlot-GitHubActions-RolePolicy` as an inline policy.
- Do not add CloudWatch alarm permissions to the GitHub role. The
  CloudFormation execution role owns those resource permissions.
- The old `iam/github-actions-deployment-policy.json` and
  `iam/cloudwatch-alarm-policy.json` files have been removed because they
  duplicated the managed-policy design and caused the inline-policy size error.
- The legacy `apply-github-actions-policy.ps1` and
  `apply-cloudwatch-alarm-policy.sh` scripts now stop safely instead of
  writing inline policies.
- No AWS X-Ray permissions are included or required.
