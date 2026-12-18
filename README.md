# InfraPilot

An AI DevOps assistant on AWS. Ask it a question about AWS, CI/CD or containers and it answers from
current documentation, with citations. Ask it to set something up and it writes the files
(GitHub Actions workflows, Dockerfiles, CloudFormation), checks them, and can deploy them: to a
free 4-hour sandbox, or to your own AWS account after you approve a preview of every change.

**Try it:** https://d310825pit4l2e.cloudfront.net (sign up with your email).

## What it does

- **Answers** from a knowledge base of AWS, GitHub, Docker and Kubernetes docs and release
  notes, refreshed monthly (Bedrock Knowledge Bases + OpenAI).
- **Writes infrastructure:** CI workflows, Dockerfiles with ECR/ECS, Lambda functions, static
  sites on S3 + CloudFront, EKS clusters, S3 buckets, SQS queues and OpenSearch domains. Every file
  passes version pins, actionlint, hadolint, cfn-lint and checkov.
- **Connects to your accounts:** the InfraPilot GitHub App reads the repos you choose and opens
  pull requests in them; a one-click stack gives it a limited role in your AWS account.
- **Deploys safely:** a CloudFormation change set preview, Approve, a live log and the outputs.
  Delete from your account when you're done.
- **Builds your site from its repo:** deploying a linked repo's site to your account builds it
  there with CodeBuild and publishes it ([decision 008](docs/decisions/008-build-from-repo.md)).
- **Scales and limits:** chat messages go through an SQS queue to at most 3 workers; per-user rate
  limits answer 429 when exceeded.

## Docs

- [Development plan and architecture](docs/DEVELOPMENT_PLAN.md)
- [Decisions](docs/decisions/), including [007: connecting GitHub and AWS](docs/decisions/007-connections.md)
- [Demo script](docs/demo.md)
- [TODO](docs/TODO.md)

## Layout

| Folder | What's in it |
|---|---|
| `data_collection/` | Document sources, fetchers, normalizer, version registry |
| `rag/` | Retrieval and the answer service |
| `assistant/` | Intent classifier, dialog, generators, validators |
| `api/` | Chat API, deploy requests, connections, actions, rate limits |
| `frontend/` | React app |
| `infra/` | AWS CDK app (all AWS resources) and the customer access template |
| `eval/` | RAG and intent evaluations and their reports |

See `InfraPilot Project Proposal.pdf` for the project proposal.
