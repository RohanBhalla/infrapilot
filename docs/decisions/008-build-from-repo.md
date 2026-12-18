# 008: Building a user's site from their repo, in their own AWS account

- **Status:** accepted
- **Date:** 2026-12-18
- **Changes:** [decision 006](006-user-code.md) ("we don't run users' code"): still true for our
  account. For deploys to the user's *own* account, InfraPilot now builds their site there.

## Context

A user linked a real repo (a React app in `project/`) and asked InfraPilot to deploy it. It created
the bucket and CloudFront in their account, then published InfraPilot's placeholder page. Their
code only went live if they built it on their machine and attached a zip before the preview, and
the card only said so in one gray line. "Deploy my repo" should deploy the repo.

## Decision

When a static site with a linked GitHub repo is deployed to the user's own account:

1. **Preview:** the API checks that the user's InfraPilotAccess role can run builds (template
   version 3). It then downloads the repo's default branch through the GitHub App (their own
   installation), removes GitHub's top folder, and keeps the snapshot for a day
   (`uploads/<id>/repo.zip`). The site's stack gets four more resources:
   - a source bucket (snapshots expire after a day);
   - a log group;
   - a build role with the InfraPilotBoundary. It can only read the snapshot, write the site
     bucket, clear the site's CloudFront cache and write its logs;
   - a CodeBuild project named `infrapilot-<id>-build`.
2. **Approve:** once the stack is up, the ops Lambda does three things through the user's role:
   - puts up a "your site is being built" page;
   - copies the snapshot into the source bucket;
   - starts the build.

   The `Account` workflow keeps polling until the build ends.
3. **The build:** `npm ci` (or yarn/pnpm), then `npm run build` in the app's folder. It checks the
   build folder has `index.html`, then runs `aws s3 sync --delete` and clears the CloudFront cache.
4. **The card:**
   - before the preview, it says the repo will be built;
   - during the deploy, it shows "Building…";
   - at the end, it shows "Built from owner/repo" and a link to the build's logs in the user's
     console.

   A failed build leaves the stack up and the card says which step failed. If the access stack is
   older, or the download fails, the card says why and the placeholder page is used.
5. **An uploaded zip still wins:** if the user attaches their own build, nothing is built.

## Why

- **Where the build runs:** `npm install` and `npm run build` run the repo's own scripts. In our
  account they could spend our money or use our IPs (decision 006). In the user's account they run
  where the code is going anyway, under a role that can only touch this one site.
- **Why CodeBuild:** it's the course's build service, it's already used for our sandbox container
  images, and it needs no servers. The user's account pays about 1¢ per build
  (general1.small, about $0.005 a minute, 2–4 minutes), and every account gets 100 free build
  minutes a month. It costs InfraPilot nothing.
- **Why a snapshot instead of a CodeBuild GitHub connection:** a GitHub connection in the user's
  account would need its own OAuth setup. The GitHub App already reads the repos the user chose.
- **Why a probe instead of the template version:** the access role can't read the access stack
  itself, so InfraPilot asks CodeBuild about a project that doesn't exist. Version 3 gets "not
  found", and older versions get "access denied".

## Not done

- **Rebuilding on every push** (a webhook). For now, deploy again from the chat, or use the
  generated GitHub Actions workflow.
- **Other build tools:** only Node sites (npm, yarn, pnpm) and plain HTML folders are built.
- **Building in the sandbox:** never, per decision 006.
