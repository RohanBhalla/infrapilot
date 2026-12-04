#!/usr/bin/env bash
# Upload the local chunks (data_collection/data/kb_export) to the docs bucket, then have the
# Knowledge Base embed what changed. Run after `cdk deploy InfraPilotKnowledge`.
#
# The sync deletes files from the bucket that are missing locally. If the local folder is empty or
# only half there (say a fetch broke partway), that would delete most of the docs and the assistant
# would refuse every question. So it does a dry run first and stops if the sync would delete more
# than MAX_DELETE_PCT percent (default 20) of the files in the bucket. Run with --force to sync anyway.
#
# Usage: scripts/sync_knowledge.sh [--force]
set -euo pipefail

FORCE=false
case "${1:-}" in
  --force) FORCE=true ;;
  "") ;;
  *) echo "Usage: $0 [--force]" >&2; exit 2 ;;
esac
MAX_DELETE_PCT="${MAX_DELETE_PCT:-20}"

STACK=InfraPilotKnowledge
SRC="$(cd "${KB_EXPORT_DIR:-$(dirname "$0")/../../data_collection/data/kb_export}" && pwd)"
output() {
  aws cloudformation describe-stacks --stack-name "$STACK" \
    --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text
}
BUCKET=$(output DocsBucketName)
KB=$(output KnowledgeBaseId)
DS=$(output DataSourceId)

DEST="s3://$BUCKET/kb_export/"

# Safety check: how many files would the sync delete, out of how many in the bucket?
LOCAL=$(find "$SRC" -type f | wc -l | tr -d ' ')
# `aws s3 ls` exits 1 when nothing matches (an empty bucket, a first upload): that's 0 files, not an error.
REMOTE=$( { aws s3 ls "$DEST" --recursive || true; } | wc -l | tr -d ' ')
DELETES=$(aws s3 sync "$SRC" "$DEST" --delete --dryrun | grep -c '^(dryrun) delete:' || true)
echo "Local files: $LOCAL. In the bucket: $REMOTE. The sync would delete: $DELETES."
if [ "$FORCE" = false ]; then
  if [ "$LOCAL" -eq 0 ] && [ "$REMOTE" -gt 0 ]; then
    echo "Stopped: $SRC is empty, so the sync would delete every doc in the Knowledge Base." >&2
    echo "Run the data pipeline first, or use --force if you really mean to empty it." >&2
    exit 1
  fi
  if [ "$REMOTE" -gt 0 ] && [ $((DELETES * 100)) -gt $((REMOTE * MAX_DELETE_PCT)) ]; then
    echo "Stopped: the sync would delete $DELETES of $REMOTE files, more than $MAX_DELETE_PCT%." >&2
    echo "Check that $SRC is complete (a fetch may have failed), or use --force to sync anyway." >&2
    exit 1
  fi
fi

echo "Uploading $SRC to $DEST ..."
aws s3 sync "$SRC" "$DEST" --delete --only-show-errors

JOB=$(aws bedrock-agent start-ingestion-job --knowledge-base-id "$KB" --data-source-id "$DS" \
  --query ingestionJob.ingestionJobId --output text)
echo "Ingestion job $JOB started; waiting ..."
while true; do
  STATUS=$(aws bedrock-agent get-ingestion-job --knowledge-base-id "$KB" --data-source-id "$DS" \
    --ingestion-job-id "$JOB" --query ingestionJob.status --output text)
  case "$STATUS" in
    COMPLETE|FAILED|STOPPED) break ;;
  esac
  sleep 20
done
aws bedrock-agent get-ingestion-job --knowledge-base-id "$KB" --data-source-id "$DS" \
  --ingestion-job-id "$JOB" --query '{status: ingestionJob.status, stats: ingestionJob.statistics,
  failures: ingestionJob.failureReasons}'
echo "Knowledge Base id: $KB  (set INFRAPILOT_KB_ID to use it from rag/ and eval/)"
[ "$STATUS" = COMPLETE ]
