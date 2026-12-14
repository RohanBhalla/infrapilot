# InfraPilot infrastructure (AWS CDK)

Everything InfraPilot runs on AWS is defined here, so it can be created with one command and
removed with another. Nothing is created by hand in the console.

## Stacks

| Stack | What it creates |
|---|---|
| `InfraPilotChat` | The chat app: S3 + CloudFront website, Cognito login, API Gateway HTTP API with a Cognito JWT authorizer, the API Lambda (`api/infrapilot_api/lambda_handler.py`: sessions, deploy requests, history; it puts each chat message on an SQS queue for the background chat worker, at most 3 at once with a dead-letter queue, and the browser checks for the reply; per-user rate limits are counters in the session table), the chat worker Lambda (`message_jobs.py`, up to 3 minutes: the assistant, searching `InfraPilotKnowledge`), the DynamoDB session table, the validator Lambda (container image with actionlint, hadolint, cfn-lint and checkov, for generated files) the artifacts bucket (generated plans, deleted after 30 days; users' site zips, uploaded by the browser with a presigned POST and deleted after a day), the `requests` table (deploy requests and history) and the sandbox deploy and teardown workflows (Step Functions plus a small ops Lambda, `deploy_workflow.py`, and a CodeBuild project that builds container sandboxes' images) and the janitor (a Lambda run every hour by an EventBridge rule that tears down sandboxes past their 4 hours) |
| `InfraPilotKnowledge` | Document search plus source-scoped ingestion: S3 docs bucket, S3 Vectors index, Bedrock Knowledge Base, source Lambda, retained pipeline-state tables, and a Step Functions Map (Titan Text Embeddings V2, no re-chunking) |
| `InfraPilotSandbox` | Limits for sandbox deploys ([decision 004](../docs/decisions/004-sandbox-deploys.md)): the CloudFormation service role that every `ip-sbx-*` stack runs as (allowed resource types only, `ip-sbx-*` names, never resources tagged `lifecycle=persistent`) and the permissions boundary every role in a sandbox must carry. Free; nothing runs on its own. The role and boundary have fixed names (`InfraPilotSandboxCloudFormation`, `InfraPilotSandboxBoundary`) so `InfraPilotChat` can refer to them |

All resources are tagged `project=infrapilot`. The stack is pay-per-use and costs close to $0
when idle. The API is throttled to 10 requests/s (burst 20), and Lambda logs are kept for 14 days.

The validator Lambda is pinged every 5 minutes by an EventBridge rule (with a tiny template, so
cfn-lint and checkov stay loaded). A cold validator can take longer than the chat waits, and the
checks then show as "skipped". The pings are about 8,640 short runs a month, inside the free tier.
Keeping one copy always on (provisioned concurrency) would cost ~$17/month at 2 GB and needs a
higher Lambda concurrency limit than the team account's 10, so it isn't used.

The validator image (~1.4 GB) is stored in the CDK bootstrap ECR repository, about $0.10/GB-month.
Each deploy that changes `assistant/` pushes a new image and the old ones stay; run
`npx aws-cdk@2 gc --unstable=gc --type=ecr` now and then to delete unused ones.

## Setup (once)

```bash
cd infra
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest            # synthesizes the stack and checks it; no AWS calls
```

You need AWS credentials for the team account in your shell and Node.js (for the CDK CLI, run
with `npx`). The deploy packages the chat Lambda with `pip` on your machine (Linux ARM wheels, no
Docker needed).

The chat Lambda reads the OpenAI key from SSM Parameter Store. CloudFormation can't create
encrypted parameters, so add it once by hand (`read -s` keeps the key off the screen and out of
your shell history):

```bash
read -s "KEY?OpenAI key: " && aws ssm put-parameter --region us-east-1 \
  --name /infrapilot/openai-api-key --type SecureString --value "$KEY" && unset KEY
```

The "Open a pull request" button puts generated GitHub Actions workflows into the team sample repo
(`GITHUB_SAMPLE_REPO` in `chat_stack.py`). It needs a fine-grained GitHub token for that repo only,
with Contents, Pull requests and Workflows set to read and write, stored the same way:

```bash
read -s "TOKEN?GitHub token: " && aws ssm put-parameter --region us-east-1 \
  --name /infrapilot/github-token --type SecureString --value "$TOKEN" && unset TOKEN
```

Users connect their own repos through the InfraPilot GitHub App
([github.com/apps/infrapilot-nyu](https://github.com/apps/infrapilot-nyu)). Its ID, client ID and
name are in `chat_stack.py`. The app was registered with:

- Callback URL `https://<site>/onboarding/github`, with "Request user authorization (OAuth) during installation" on, and user tokens set to expire
- Webhook off
- Repository permissions: Contents, Pull requests and Workflows read and write (Metadata read)

Its private key and client secret go in SSM:

```bash
aws ssm put-parameter --region us-east-1 --name /infrapilot/github-app-key --type SecureString \
  --value file:///path/to/the-app.private-key.pem
read -s "SECRET?Client secret: " && aws ssm put-parameter --region us-east-1 \
  --name /infrapilot/github-app-client-secret --type SecureString --value "$SECRET" && unset SECRET
```

Users connect their own AWS account with the template in `customer_access.py`. The chat stack
publishes it to the only public folder we have (`onboarding/` in the `PublicFiles` bucket), because
CloudFormation's one-click "quick-create" link only accepts an S3 URL. Setup gives each user a link
with their own external ID; the stack makes the `InfraPilotAccess` role (only our account, only
with that ID), the `InfraPilotDeploy` role CloudFormation uses, and the `InfraPilotBoundary`
permissions boundary. Deleting the stack removes InfraPilot's access.

Deploys into a user's account run in the `Account` state machine: each step (preview a change set,
run it, delete the stack) is the ops Lambda assuming that user's `InfraPilotAccess` role
(`api/infrapilot_api/account_ops.py`). When the template changes, bump `TEMPLATE_VERSION` in
`customer_access.py`; users update their stack with the same template URL (Update → Replace
current template).

### Slack (optional): "@infrapilot" in a channel

People can ask InfraPilot in Slack: `@infrapilot how do I cache npm in GitHub Actions?` gets an
answer with its sources, or generated files, in the message's thread, and replies in the thread
continue the conversation (`api/infrapilot_api/slack.py`). It's off until you deploy with
`-c slack=true`, after these steps:

1. Create the app: [api.slack.com/apps](https://api.slack.com/apps) → **Create New App** → **From a
   manifest** → pick the workspace → paste `infra/slack-app-manifest.yaml` with `<api-url>`
   replaced by the `ApiUrl` output of `InfraPilotChat`. Slack checks that URL only after the deploy
   in step 3, so leave the Event Subscriptions warning for now.
2. Install it to the workspace (**Install App**), then put its two secrets in SSM: the **Signing
   Secret** (Basic Information) and the **Bot User OAuth Token** (`xoxb-…`, OAuth & Permissions):

   ```bash
   read -s "S?Signing secret: " && aws ssm put-parameter --region us-east-1 \
     --name /infrapilot/slack-signing-secret --type SecureString --value "$S" && unset S
   read -s "T?Bot token: " && aws ssm put-parameter --region us-east-1 \
     --name /infrapilot/slack-bot-token --type SecureString --value "$T" && unset T
   ```
3. Deploy the chat stack with Slack on: `npx aws-cdk@2 deploy InfraPilotChat --exclusively -c slack=true`
   (with the usual `-c alertEmail=…`). Then, under **Event Subscriptions**, click **Retry** next to
   the request URL until it says *Verified*.
4. In a channel: `/invite @infrapilot`, then mention it.

How it stays safe: the route has no Cognito authorizer (Slack can't send one), so the Lambda checks
Slack's signature on every request and refuses anything unsigned or more than 5 minutes old. Each
Slack user is their own InfraPilot user (`slack-<team>-<user>`) with the same per-user rate limits
as the web app; mentions go through the same chat queue and worker. Slack's repeat deliveries are
answered once. Slack only gets answers and files: deploying, pull requests and downloads stay in
the web app, which replies link to.

### Emails to users about their requests (optional)

Users get an email when their deploy request is **deployed** (with its outputs), **fails** (with
the reason), has a **change preview ready** (own-account deploys), is **deleted**, or when their
sandbox **ends within the hour** (`api/infrapilot_api/notifier.py`). The requests table's stream
feeds a small notifier Lambda, so nothing in the deploy flow changes or waits; the hourly janitor
marks sandboxes ending soon, once, and that mark goes through the same stream. Emails go to the
address the user signed up with (Cognito); Slack users have none and get nothing.

It's off until you deploy with a sender address:

1. Deploy: `npx aws-cdk@2 deploy InfraPilotChat --exclusively -c notifyFrom=<sender address>`
   (with the usual `-c alertEmail=…`). This turns on the table's stream, adds the notifier and
   registers the sender with Amazon SES.
2. SES emails the sender a link: click it to verify the address.
3. New accounts start in the **SES sandbox**, which only sends to verified addresses. For a demo,
   verify each teammate's address (SES console → Identities → Create identity → Email address).
   To email any user, request production access (SES console → Account dashboard → Request
   production access).
4. Try it: deploy a sandbox and look for the "is live" email, then delete it for "was deleted".

Cost: about $0 (SES is $0.10 per 1,000 emails); the notifier's error alarm is the 11th alarm
(about $0.10 a month past CloudWatch's free 10).

Bootstrap the account once. This creates a small S3 bucket and the IAM roles CDK
deploys with:

```bash
npx aws-cdk@2 bootstrap aws://<account-id>/us-east-1
```

## Deploy

```bash
(cd ../frontend && npm ci && npm run build)   # the stack uploads frontend/dist
npx aws-cdk@2 diff                            # review the changes first
npx aws-cdk@2 deploy
```

Docker must be running: CDK builds the validator image (`assistant/validator/Dockerfile`) for ARM.

The deploy uploads the website, writes `config.json` next to it with the real Cognito and API
values (the frontend reads it at startup), and clears the CloudFront cache. The outputs print
the website URL, API URL, and Cognito IDs.

Then add a test user in the Cognito console (**User pools → Users → Create user**). Self sign-up
is off, so only users the team creates can sign in.

For local frontend development against the deployed API, copy the outputs into
`frontend/.env.development.local` (see `frontend/.env.example`; not `.env.local`, which Vite also
reads when building for deploy). `http://localhost:5173` is already allowed
for Cognito sign-in and CORS.

The knowledge stack also creates an EventBridge Scheduler job. By default it starts the state machine
on the first day of every month at 7:00 AM Eastern (`cron(0 7 1 * ? *)`). The schedule starts the state machine—not
the source Lambda directly—so the Map can process up to four sources concurrently and the Bedrock
finalizer runs after every source has been attempted. A failed source keeps its previously published
content and does not block the others; the refresh starts with the sources that succeeded, then the
execution ends as `FAILED` (`SourcesFailed`) so the failure is visible. Each Lambda has a 14-minute timeout and
writes source state to the `PipelineState` table.

To change the schedule without editing Python, pass CDK context values during deployment:

```bash
npx aws-cdk@2 deploy InfraPilotKnowledge \
  -c ingestionSchedule='cron(0 7 ? * MON-FRI *)' \
  -c ingestionScheduleTimezone='America/New_York'
```

Useful options are:

| Use case | Scheduler expression |
|---|---|
| Monthly full documentation refresh | `cron(0 7 1 * ? *)` |
| Daily refresh | `cron(0 7 ? * * *)` |
| Weekdays only | `cron(0 7 ? * MON-FRI *)` |
| Twice daily | `cron(0 7,19 ? * * *)` |
| Every six hours | `rate(6 hours)` |

Monthly is appropriate when upstream documentation changes slowly. Use daily or weekly overrides
for release and version sources that need fresher updates. Avoid overlapping runs if a previous
execution can take longer than the schedule interval.

## Load the documents into the Knowledge Base

After deploying `InfraPilotKnowledge`, upload the local chunks and start an ingestion job:

```bash
scripts/sync_knowledge.sh
```

It syncs `data_collection/data/kb_export/` to the docs bucket (adding, updating and deleting files)
and waits for the Knowledge Base to embed the changes. It does a dry run first and stops if the
sync would delete more than 20% of the files in the bucket, or if the local folder is empty, since
that usually means a fetch failed partway. Check the folder, then rerun with `--force` if the
deletes are intended (`MAX_DELETE_PCT=50` changes the limit). Embedding the full corpus once costs about
$0.07 with Titan V2. To search it from `rag/` or `eval/`, set `INFRAPILOT_KB_ID` to the printed id
and use `--backend kb`.

## Tear down

```bash
npx aws-cdk@2 destroy
```

This deletes everything, including the session table and the Cognito users.
