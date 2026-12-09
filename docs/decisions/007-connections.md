# 007: Connecting users' GitHub and AWS accounts

- **Status:** accepted
- **Date:** 2026-12-08
- **Changes:** [decision 006](006-user-code.md), point 1 (private repos are now read, through the GitHub App);
  [decision 004](004-sandbox-deploys.md) (deploys can now also go to the user's own account)

## Context

The TA's feedback (2026-12-07): InfraPilot should be useful in production. Users should connect it
to their own GitHub and AWS, then have it create real services there: put a file in S3, host a
site, set up SQS, build an OpenSearch cluster. It also needs rate limits and queues so it scales.

## Decision

### 1. GitHub: an InfraPilot GitHub App, not a personal token

- The user installs the app on the repos they choose (permissions: contents, pull requests and
  workflows, read and write; metadata read). GitHub asks them to sign in during the install, and
  InfraPilot checks that the installation is theirs (`GET /user/installations` with that sign-in)
  before saving it. A one-time `state` value (15 minutes) stops a forged callback.
- Each call uses a short-lived installation token (cached for 50 minutes, never stored).
- InfraPilot only reads or opens pull requests in repos from the user's own installations. Only
  workflow, `infra/`, `k8s/` and Docker files can go into a PR.
- The app's private key and client secret are SSM SecureStrings and are read at run time.

### 2. AWS: a role in the user's account, assumed with their own external ID

- **Setup** opens a CloudFormation quick-create link for a public template
  (`infra/infrapilot_infra/customer_access.py`), with the user's own random external ID already
  filled in. The stack creates three things:
  - `InfraPilotAccess`: assumable only by InfraPilot's AWS account, and only with that external
    ID. It can manage `infrapilot-*` stacks and change sets (always through the deploy role), put
    files in `infrapilot-*` buckets and send to `infrapilot-*` queues. Nothing else.
  - `InfraPilotDeploy`: the role CloudFormation itself uses. It can create the resource types
    InfraPilot generates, with `infrapilot-*` names.
  - `InfraPilotBoundary`: every role an `infrapilot-*` stack makes must carry this permissions
    boundary.
- The user pastes the stack's `RoleArn` output into InfraPilot, which checks it by assuming the
  role. Deleting the stack disconnects InfraPilot completely.
- The external ID means another InfraPilot user can't point InfraPilot at this account, even if
  they learn the role's ARN (the "confused deputy" problem).

### 3. Nothing changes without a preview the user approves

- "Deploy to my AWS account" first creates a CloudFormation **change set** and shows its exact
  list of changes. Only **Approve and deploy** runs it; **Cancel** throws it away.
- The user's resources are never deleted automatically (unlike 4-hour sandboxes). **Delete from my
  account** asks first, then empties the stack's buckets and deletes it.
- Every step runs in the ops Lambda through the user's role (`api/infrapilot_api/account_ops.py`,
  the `Account` Step Functions workflow). The workflow's input holds only ids, never credentials.
- An ECS service isn't deployed to the user's account yet: its image has to be in their ECR first.

### 4. New services, and actions on them

- Generators for a private S3 bucket, an SQS queue (dead-letter queue and alarm) and a small
  OpenSearch domain (course Assignment 3 settings). OpenSearch is billed by the hour, so the chat
  asks for consent first, like EKS.
- On a live bucket: **Upload a file**, a 15-minute presigned POST straight from the browser to the
  user's bucket (the file never passes through InfraPilot). On a live queue: **Send a test
  message**. Both use the user's role.

### 5. Limits and queues

- Chat messages go through an SQS queue to a worker (at most 3 at once), with a dead-letter queue
  and its alarm: the Assignment 1 pattern.
- Per-user limits, kept as counters in DynamoDB: 20 messages per 5 minutes and 200 a day; 10
  deploys, 10 pull requests and 20 actions a day. Over a limit, the API answers 429 with
  `Retry-After`. API Gateway's stage throttle (10 requests a second) stays as the overall limit.

## Why

- A GitHub App gives short-lived, per-repo tokens that the user controls on GitHub. A personal
  token would reach everything the person can.
- A cross-account role is how AWS products connect to customers' accounts. No AWS keys are
  stored, the user can see exactly what the role allows, and deleting one stack disconnects it.
- A change set preview makes every change visible before it happens, which is what someone
  trusting a tool with their account needs.
- Counters in the existing sessions table and an SQS queue add no new service to pay for.

## Tested (2026-12-08, personal account 088850687383)

- **Access:** the role works with the external ID. A wrong external ID, other buckets, IAM, and
  stacks not named `infrapilot-*` are refused.
- **Static site, Lambda, S3 bucket, SQS queue:** each one previewed, approved, deployed and used,
  then deleted.
- **Upload a file / send a test message:** the file landed in the bucket, and the message was
  waiting in the queue.
- **OpenSearch:** the chat asked for consent first. The domain was then previewed and created
  (about 16 minutes). It refused unsigned requests (403) and plain HTTP, and was then deleted.
- **A bug only a real deploy found:** an SQS queue policy may name only one queue per statement.
  cfn-lint and checkov passed the template, but AWS refused it (fixed in #48).

## Not done

- Webhooks (redeploy on merge), deploying from the user's own CI only, EKS in the user's account,
  and per-user cost reports.
- Uninstalling the GitHub App from InfraPilot (Disconnect only forgets it; the user removes it on
  GitHub).
