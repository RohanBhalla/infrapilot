# InfraPilot to-do list

What's left to build, in the order we plan to do it. Update this file in the same PR as the
work: tick the box and add the PR number. Details for each item are in the
[development plan](DEVELOPMENT_PLAN.md) and the [decisions](decisions/).

Last updated: 2026-12-07

## Now: a product users connect to (TA feedback, 2026-12-07)

The TA asked for something useful in production: onboarding through a GitHub App, connecting the
user's own AWS account, real deploys there (S3, sites, SQS, OpenSearch), and rate limits and
queues so it scales. One PR per step, each deployed and tested before the next.

- [x] 1. Chat queue and rate limits: messages go through SQS (at most 3 workers at once, a dead-letter queue and its alarm); per-user limits of 20 messages per 5 minutes, 200 a day, 10 deploys and 10 PRs a day (429 with Retry-After) (#40)
- [x] 2. GitHub App: a Setup page installs it on your repos (checked with GitHub's user sign-in and a one-time state value); the chat reads private repos you chose; pull requests go to your own repo, with any generated file (#41); one **Connect GitHub** button that always comes back to InfraPilot, and Setup refreshes when you return to the tab (#44)
- [x] 3. Connect AWS: a one-click CloudFormation stack (`infra/infrapilot_infra/customer_access.py`) creates a limited role in your account, usable only by InfraPilot with your own external ID; Setup verifies it by assuming the role. Anyone can now sign up (email verified with a code) (#45)
  - [x] Try it with the personal AWS account (2026-12-08): the role works with the external ID; other buckets, IAM, other stacks and a wrong external ID are refused
- [x] 4. Deploy to your account: "Deploy to my AWS account" on a plan → a change set preview (the exact list of changes) → Approve and deploy → outputs; Delete (with a confirmation) empties its buckets and deletes the stack. Every AWS call runs in the ops Lambda through the user's role (`account_ops.py`, the `Account` workflow); the access template is now version 2 (#46)
  - [x] Try a static site and a Lambda in the personal account (2026-12-08): both previewed, deployed and answered; Delete removed them; a cancelled preview left nothing behind
- [x] 5. New services and actions: generators for a private S3 bucket, an SQS queue (dead-letter queue and alarm; FIFO optional) and a small OpenSearch domain (Assignment 3 settings, asks before the hourly cost); **Upload a file** and **Send a test message** on their cards (through the user's role, counted as actions); "what's in my AWS account?" in the chat
  - [x] Try a bucket, a queue and OpenSearch in the personal account (2026-12-08): a file uploaded to the bucket; a test message waiting in the queue (after the #48 policy fix); OpenSearch asked for consent, was live in about 16 minutes, refused unsigned and plain-HTTP requests, and was deleted
  - [x] Re-run the intent eval with the new cases (2026-12-08): 142 cases, intent accuracy 1.00, slot F1 0.944; all 13 new cases right
- [x] Repos with the app in a subfolder (e.g. `project/`): the reader looks one folder down when the top has no app, and the CI and site workflows run there (checked on obeano-landing: React in `project/`, built to `project/dist`)
- [x] 6. Docs: [decision 007](decisions/007-connections.md) (connecting GitHub and AWS), the [demo script](demo.md), the architecture section in the development plan, and the README
  - [ ] End to end with a second person's GitHub and AWS accounts (a teammate signs up, connects both, deploys a site)
- [x] 7. Emails to users about their requests (TA feedback: tell users when things happen): deployed (with outputs), failed (with the reason), change preview ready, deleted, and "ends within the hour" (the janitor marks it once). The requests table's stream feeds a notifier Lambda that emails through SES; off until deployed with `-c notifyFrom=<sender>`
  - [ ] Deploy with a verified sender, verify the team's addresses (SES sandbox), and try a sandbox: live, ending soon, deleted
- [x] 8. A simpler sign-up: our own form asks only for an email and a password, then the emailed code, and makes the username in the background (the user pool refuses a username that looks like an email, and that can't change without replacing the pool). Sign in with your email
- [x] 9. Build a site from its repo in the user's own account ([decision 008](decisions/008-build-from-repo.md)): a repo snapshot through the GitHub App, a CodeBuild project in the site's stack (scoped role with the boundary), npm/yarn/pnpm build, upload and cache clear; the card shows the build and its logs. Access template version 3
  - [ ] Users update their InfraPilotAccess stack to version 3 (Update stack, same template link)
  - [ ] Try it end to end with obeano-landing in the personal account

## Earlier: users' own sites ([decision 006](decisions/006-user-code.md))

- [x] Decision 006: accept a public repo link (read for context) and a static site zip, never run users' code (#20)
- [x] Read a linked public GitHub repo to fill in the chat's questions (`assistant/infrapilot_assistant/repo.py`) (#20)
- [x] Deploy the repo reading to AWS and try it with a real repo (2026-11-24: a React repo filled in `build`, a Python repo the language and version)
- [x] Static site zip upload (#21, deployed 2026-11-27)
  - [x] `POST /requests/{id}/upload`: a short-lived S3 upload link (`uploads/<request>/site.zip`, deleted after 1 day)
  - [x] Checks before deploy: ≤ 20 MB zipped, ≤ 50 MB unzipped, ≤ 1,000 files, web file types only, an `index.html`, no `..` or absolute paths, no links
  - [x] The sandbox ops Lambda copies the checked files into the site bucket instead of the sample page
  - [x] Upload button on the deploy card (before Approve), with the reason shown when a zip is refused
  - [x] Tests
  - [x] AWS run through the API: bad zip refused (names `upload.php`), good zip deployed, HTML/CSS/JS served with the right types, torn down cleanly
  - [x] Browser run on the live site (2026-11-27): bad zip refused on the card, good zip deployed and showed the page with its CSS and JS, torn down from the card

## Waiting on AWS deploy

- [x] Deploy PR #19 (keep the file checker warm): a new plan's checks show "passed" (2026-11-24). Right after a deploy the checker needs ~45 s to warm up

## Not yet tried on AWS

- [x] Sign-in on the live site broke (localhost redirect baked into the build); fixed and deployed in #23

- [x] Lambda sandbox with a function URL through the API (2026-11-27): deployed, URL returned the placeholder, torn down
- [x] Lambda sandbox with the other triggers through the API (2026-12-01): API Gateway URL answered, an S3 upload ran the function, the every-minute schedule ran it each minute; each deleted from the chat
- [x] Dockerfile + ECR-only plan in the sandbox (2026-11-27): repository created and deleted
- [x] Keep every checker part warm: the ping only loaded the CloudFormation checks, so a plan with a Dockerfile took ~15 s and its checks showed "skipped" (fixed in #22, deployed: the same container plan now shows all five checks passed)
- [x] Container plans always included a GitHub Actions workflow, even when the user said no: added a `ci_deploy` choice like the other generators (#27). Without it, the setup steps say how to push the image by hand; both plans pass every check on the AWS validator

## Later: deploy plan (Features 4.2 and 4.3)

- [x] Step 7.3: GitHub Actions target: "Open a pull request" under a workflow reply puts it in the team sample repo `RohanBhalla/infrapilot-sample-site` (fine-grained token in SSM `/infrapilot/github-token`) (#36)
- [x] Step 7.3 checked on AWS (2026-12-04): the chat read the sample repo, the button opened PR #1 there, its `ci` check passed; asking again returned the same PR
- [x] Step 7.4: Container on ECS (#37). Approving a container plan with an ECS service creates the stack, CodeBuild builds the plan's Dockerfile around a team sample app (Node.js, Python or Go; never the user's code) and pushes it, then the service starts and the card links to the task's address. About 2¢/hour while it runs; deleted after 4 hours like every sandbox
  - [x] AWS run (2026-12-04): Node.js and Python apps each deployed in ~6 minutes, answered on their public address, and were deleted in ~2.5 minutes
  - [x] Found and fixed on the way: the generated security group rule description had an apostrophe, which EC2 refuses (every ECS plan failed to create); a crashing container left the service update waiting for hours (now cancelled after 25 minutes, with the task's stop reason shown)
- [x] Step 7.5: EKS test window (#37, `eval/e2e/eks_window.py`). 2026-12-04, Auto Mode: stack in 12 minutes, the sample app answered, the HPA scaled it to 2 pods under load, everything deleted in 25 minutes (about $0.10)
  - [x] Found and fixed: Auto Mode has no metrics-server, so the HPA had no CPU numbers; the generator now adds the add-on (checked live in the same window)
  - [ ] Not yet tried live: the Cluster Autoscaler version (needs its Helm install in the script), and enough load to make Auto Mode add a second node
- [x] Step 8: tear down from the chat ("delete my site") (#25, deployed 2026-11-30). AWS run: "nothing running", "still being created", "no" kept it, "yes" deleted it (stack gone, no lock left)
  - [x] The question names the kind of sandbox ("Delete your static site at …?") instead of the plan's long summary (#26, deployed and checked on AWS 2026-11-30)
- [x] Feature 4.3: explain pasted failures from the log itself (#30). On 31 real failure logs, the right cause went from 0.46 to 0.95.
- [ ] Feature 4.3: commit the explain eval (31 logs, `infrapilot-eval explain`). It's kept locally for now.
- [x] Feature 4.3: the EKS generator (#31): Karpenter through EKS Auto Mode or the Cluster Autoscaler, plus a sample app with an HPA. Passes cfn-lint and checkov (CloudFormation and Kubernetes). Not deployed: EKS is paid and team-only

## Later: hardening and demo (Phases 5 and 6)

- [ ] Phase 5: end-to-end evaluation and hardening
  - [x] Infra tests run on a fresh clone: a stand-in `versions.json` in `infra/tests/fixtures/` (they failed without the data pipeline's file)
  - [x] Chat messages run in a background worker (up to 3 minutes) so slow replies no longer hit the API's 29 s limit; an unsure task switch keeps the current task until the user says yes (#38). The chat error and throttle alarms watch both the API and the worker
  - [x] Tried #38 on AWS (2026-12-07): question 16 s and container plan 17 s through the worker, a second message while one runs gets 409, another user's job 404, the live site shows the pending message and the reply, no worker errors, all 9 alarms OK. The model was never unsure enough to ask "did you mean…?", so that path is covered by unit tests only

- [ ] Phase 6: stretch goals and the demo
  - [x] Slack `@infrapilot`: a signed `POST /slack/events` route queues each mention on the chat queue (same per-user limits), and the worker replies in the thread with the answer, its sources and any generated files; one thread is one conversation. Off until deployed with `-c slack=true` (setup in `infra/README.md`)
  - [ ] Create the Slack app in the team workspace, put its two secrets in SSM, deploy with `-c slack=true`, and try a question and a workflow in a channel
  - [x] Download generated files: a Download button on each file, and "Download all (.zip)" under each reply with files (every file at its path, plus a README with the setup steps). Built in the browser, no backend change
  - [x] Tried on the live site (2026-12-05): a container plan showed Download on all 3 files, and the zip held them at their paths plus a README with the setup steps
  - [x] Clearer reply actions: one row with Deploy to my AWS account first, then sandbox, pull request and download, hovering a button says what it does; files start collapsed and show as colored code with their kind (CloudFormation template, workflow…); sources are labeled
  - [x] Icons: GitHub, GitHub Actions, Docker and Kubernetes logos, and a tile per AWS service in its AWS category color, on Setup, the chat (reply service, files, actions, examples) and Deploys

## Not doing (decision 006)

- Uploading Lambda code, or building from a repo with CodeBuild: users' code would run in the team account. Team-only if ever added.
- Reading private repos (needs a GitHub sign-in).
