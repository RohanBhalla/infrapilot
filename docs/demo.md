# Demo script: InfraPilot in your own accounts (about 5 minutes)

Site: https://d310825pit4l2e.cloudfront.net. Sign in first. Have the AWS console open on the
connected account (us-east-1), and GitHub open on `infrapilot-sample-site`.

## Before the demo (once)

- Setup shows GitHub and AWS as connected.
- Nothing is left in **Deploys** from an earlier run (delete it, or it will appear in step 5's list).
- Optional, to save time: deploy the site from step 3 ten minutes ahead (CloudFront takes about 4
  minutes), and show the finished card.

## 1. Onboarding (30 s): Setup page

- **Connect GitHub:** the InfraPilot GitHub App, installed only on the repos you choose.
- **Connect your AWS account:** a one-click CloudFormation stack makes a limited role. InfraPilot
  can use it only with this user's own external ID, and only on `infrapilot-*` stacks.
- Point out: there are no AWS keys anywhere, and deleting the stack disconnects InfraPilot.

## 2. Reading a private repo (45 s): Chat

Pick `RohanBhalla/infrapilot-sample-site` in the repo menu, then **Add CI**. Or send:

> Add a CI workflow for https://github.com/RohanBhalla/infrapilot-sample-site

- It reads the repo through the app (Node, npm, version) and writes a workflow.
- The checks on every file: version pins, actionlint, cfn-lint, checkov.
- **Open a pull request** → the PR appears on GitHub, opened by `infrapilot-nyu`.

## 3. Deploy to my AWS account, with a preview (90 s)

> Host a static website on S3 with CloudFront. It's a React app built into dist/.

- Click **Deploy to my AWS account**, then **Preview the changes**. The table lists exactly what
  will be created. Nothing exists yet.
- Click **Approve and deploy**. The live log shows each resource. The card ends with the site URL.
- In the AWS console, show the `infrapilot-…` stack.

## 4. The TA's services: S3, SQS, OpenSearch (90 s)

> Create an S3 bucket for uploads

- Deploy it to your account (preview, then approve, about 30 s), then **Upload a file** on its card.
  The file goes straight from the browser to the bucket.

> Set up an SQS queue with a dead-letter queue

- Deploy it, then **Send a test message**. Show the message waiting in the console (SQS → the
  queue → Send and receive messages → Poll).

> Create an OpenSearch cluster

- The chat asks first: "billed by the hour, about $0.04/hour. Is that OK?" Say no ("no thanks")
  to show it stops. Only say yes if there's time: a domain takes about 15 minutes to create.

## 5. What's running, and cleanup (30 s)

> What do I have deployed in my AWS account?

- It lists the bucket, the queue and the site, with their links.
- **Deploys** → **Delete from my account** on each: it asks first, then empties the buckets and
  deletes the stack.

## 6. Scale and limits (30 s, talk over a slide or the code)

- Messages go through an SQS queue to at most 3 workers, with a dead-letter queue and an alarm
  (the Assignment 1 pattern).
- Per-user limits: 20 messages per 5 minutes, 10 deploys a day, 20 actions a day. Over a limit,
  the API answers 429 with "try again in N minutes".
- 10 CloudWatch alarms and a budget alarm email the team.

## If something goes wrong

- **A card says "can't reach AWS account":** the InfraPilotAccess stack was changed or deleted.
  Reconnect on Setup.
- **A preview fails:** the card shows CloudFormation's reason. Ask the chat to change the plan.
- **"You've reached the limit":** wait the time it says, or use another test user.
