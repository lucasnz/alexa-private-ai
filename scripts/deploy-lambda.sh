#!/usr/bin/env bash
# Package and deploy the Lambda function.
# Code-only update; use full-deploy.sh to change settings or infrastructure.
# Usage: ./scripts/deploy-lambda.sh [function-name]

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${DEPLOY_ENV_FILE:-$REPO_ROOT/deploy.env}"
if [ -f "$ENV_FILE" ]; then
    set -a; . "$ENV_FILE"; set +a
fi

FUNCTION_NAME="${1:-${FUNCTION_NAME:-alexa-my-agent-lambda}}"
REGION="${AWS_REGION:-us-east-1}"
mkdir -p "$REPO_ROOT/.build"
ZIP_PATH="$REPO_ROOT/.build/$FUNCTION_NAME.zip"

cd "$(dirname "$0")/../lambda"

echo "Packaging Lambda..."
rm -f "$ZIP_PATH"
zip -r "$ZIP_PATH" lambda_function.py llm_providers.py openwebui_agent.py async_jobs.py

echo "Deploying to $FUNCTION_NAME..."
aws lambda update-function-code \
    --function-name "$FUNCTION_NAME" \
    --zip-file "fileb://$ZIP_PATH" \
    --region "$REGION"

echo "Waiting for update..."
aws lambda wait function-updated --function-name "$FUNCTION_NAME" --region "$REGION"

echo "Done."

if [ "${AI_ASYNC_ENABLED:-false}" = "true" ]; then
    WORKER_NAME="${AI_WORKER_FUNCTION:-alexa-my-agent-worker}"
    aws lambda update-function-code --function-name "$WORKER_NAME" \
        --zip-file "fileb://$ZIP_PATH" --region "$REGION"
    aws lambda wait function-updated --function-name "$WORKER_NAME" --region "$REGION"
fi
