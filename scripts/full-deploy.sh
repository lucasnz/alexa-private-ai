#!/usr/bin/env bash
# Full, re-runnable deployment for the Alexa Private AI skill.
#
#   cp deploy.env.example deploy.env   # then edit
#   ./scripts/full-deploy.sh
#
# Requires: aws CLI (credentials configured), ask CLI (authenticated), zip, python3.
# Every step checks whether the resource exists first, so real errors are not hidden.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="${DEPLOY_ENV_FILE:-$REPO_ROOT/deploy.env}"
if [ -f "$ENV_FILE" ]; then
    set -a; . "$ENV_FILE"; set +a
fi

FUNCTION_NAME="${FUNCTION_NAME:-alexa-my-agent-lambda}"
ROLE_NAME="${ROLE_NAME:-${FUNCTION_NAME}-role}"
TABLE_NAME="${DYNAMODB_TABLE:-alexa-my-agent-sessions}"
JOBS_TABLE="${AI_JOBS_TABLE:-alexa-my-agent-jobs}"
WORKER_NAME="${AI_WORKER_FUNCTION:-alexa-my-agent-worker}"
WORKER_TIMEOUT="${AI_WORKER_TIMEOUT_SECONDS:-60}"
REGION="${AWS_REGION:-us-east-1}"
LAMBDA_TIMEOUT="${LAMBDA_TIMEOUT:-10}"
ASK_PROFILE="${ASK_PROFILE:-default}"
ACCOUNT_ID="${AWS_ACCOUNT_ID:-$(aws sts get-caller-identity --query Account --output text)}"

if [ -z "${AI_PROVIDER:-}" ]; then
    echo "ERROR: set AI_PROVIDER in deploy.env (openwebui | openai | tensorx | hermes | custom)"
    exit 1
fi

for tool in aws ask zip python3; do
    command -v "$tool" >/dev/null || { echo "ERROR: $tool not found on PATH"; exit 1; }
done

echo "Account $ACCOUNT_ID, region $REGION, function $FUNCTION_NAME, provider ${AI_PROVIDER:-<unset>}"

case "$REGION" in
    us-east-1|us-west-2|eu-west-1|ap-northeast-1) ;;
    *) echo "WARNING: Alexa Skills Kit triggers are only offered in us-east-1, us-west-2,"
       echo "         eu-west-1 and ap-northeast-1; $REGION will probably fail at step 5." ;;
esac

# --------------------------------------------------------------------------- #
echo "[1/7] IAM role"
# --------------------------------------------------------------------------- #
if aws iam get-role --role-name "$ROLE_NAME" >/dev/null 2>&1; then
    echo "  exists"
    NEW_ROLE=false
else
    aws iam create-role --role-name "$ROLE_NAME" --assume-role-policy-document '{
      "Version": "2012-10-17",
      "Statement": [{"Effect": "Allow",
                     "Principal": {"Service": "lambda.amazonaws.com"},
                     "Action": "sts:AssumeRole"}]}' >/dev/null
    NEW_ROLE=true
fi

aws iam attach-role-policy --role-name "$ROLE_NAME" \
    --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole

# put-role-policy is an upsert, so no existence check is needed.
aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name AlexaMyAgentDynamoDBPolicy \
    --policy-document '{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:UpdateItem"],
    "Resource": ["arn:aws:dynamodb:'"$REGION"':'"$ACCOUNT_ID"':table/'"$TABLE_NAME"'",
                 "arn:aws:dynamodb:'"$REGION"':'"$ACCOUNT_ID"':table/'"$JOBS_TABLE"'"]
  }]}'

if [ -n "${AI_API_KEY_SSM_PARAM:-}" ]; then
    PARAM_PATH="${AI_API_KEY_SSM_PARAM#/}"
    aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name AlexaMyAgentSsmApiKey \
        --policy-document '{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "ssm:GetParameter",
     "Resource": "arn:aws:ssm:'"$REGION"':'"$ACCOUNT_ID"':parameter/'"$PARAM_PATH"'"},
    {"Effect": "Allow", "Action": "kms:Decrypt", "Resource": "*",
     "Condition": {"StringEquals": {"kms:ViaService": "ssm.'"$REGION"'.amazonaws.com"}}}
  ]}'
fi

if [ "$NEW_ROLE" = true ]; then
    echo "  waiting for new role to propagate"
    sleep 10
fi

# Permit Alexa Lambda to enqueue only its own worker; no wildcard invocation.
aws iam put-role-policy --role-name "$ROLE_NAME" --policy-name AlexaAsyncWorkerInvoke \
    --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Allow",
    "Action":"lambda:InvokeFunction","Resource":"arn:aws:lambda:'"$REGION"':'"$ACCOUNT_ID"':function:'"$WORKER_NAME"'"}]}'

# --------------------------------------------------------------------------- #
echo "[2/7] API key (SSM)"
# --------------------------------------------------------------------------- #
if [ -n "${AI_API_KEY_SSM_PARAM:-}" ] && [ -n "${AI_API_KEY:-}" ]; then
    # Store the key you supplied in deploy.env as a SecureString, then make
    # sure the plain value is NOT copied into the Lambda environment.
    aws ssm put-parameter --region "$REGION" --name "$AI_API_KEY_SSM_PARAM" \
        --type SecureString --value "$AI_API_KEY" --overwrite >/dev/null
    echo "  stored in $AI_API_KEY_SSM_PARAM"
    unset AI_API_KEY
elif [ -n "${AI_API_KEY_SSM_PARAM:-}" ]; then
    aws ssm get-parameter --region "$REGION" --name "$AI_API_KEY_SSM_PARAM" >/dev/null \
        || { echo "ERROR: SSM parameter $AI_API_KEY_SSM_PARAM not found; set AI_API_KEY once to create it"; exit 1; }
    echo "  using existing $AI_API_KEY_SSM_PARAM"
else
    echo "  skipped (AI_API_KEY_SSM_PARAM not set)"
fi

# --------------------------------------------------------------------------- #
echo "[3/7] DynamoDB table"
# --------------------------------------------------------------------------- #
if aws dynamodb describe-table --region "$REGION" --table-name "$TABLE_NAME" >/dev/null 2>&1; then
    echo "  exists"
else
    aws dynamodb create-table --region "$REGION" --table-name "$TABLE_NAME" \
        --attribute-definitions AttributeName=userId,AttributeType=S \
        --key-schema AttributeName=userId,KeyType=HASH \
        --billing-mode PAY_PER_REQUEST >/dev/null
    aws dynamodb wait table-exists --region "$REGION" --table-name "$TABLE_NAME"
fi
TTL_STATUS=$(aws dynamodb describe-time-to-live --region "$REGION" --table-name "$TABLE_NAME" \
    --query TimeToLiveDescription.TimeToLiveStatus --output text)
if [ "$TTL_STATUS" = "ENABLED" ] || [ "$TTL_STATUS" = "ENABLING" ]; then
    echo "  TTL $TTL_STATUS"
else
    aws dynamodb update-time-to-live --region "$REGION" --table-name "$TABLE_NAME" \
        --time-to-live-specification Enabled=true,AttributeName=ttl >/dev/null
fi

if [ "${AI_ASYNC_ENABLED:-false}" = "true" ]; then
    if ! aws dynamodb describe-table --region "$REGION" --table-name "$JOBS_TABLE" >/dev/null 2>&1; then
        aws dynamodb create-table --region "$REGION" --table-name "$JOBS_TABLE" \
            --attribute-definitions AttributeName=userId,AttributeType=S AttributeName=jobId,AttributeType=S \
            --key-schema AttributeName=userId,KeyType=HASH AttributeName=jobId,KeyType=RANGE \
            --billing-mode PAY_PER_REQUEST >/dev/null
        aws dynamodb wait table-exists --region "$REGION" --table-name "$JOBS_TABLE"
    fi
    JOB_TTL=$(aws dynamodb describe-time-to-live --region "$REGION" --table-name "$JOBS_TABLE" \
        --query TimeToLiveDescription.TimeToLiveStatus --output text)
    if [ "$JOB_TTL" != "ENABLED" ] && [ "$JOB_TTL" != "ENABLING" ]; then
        aws dynamodb update-time-to-live --region "$REGION" --table-name "$JOBS_TABLE" \
            --time-to-live-specification Enabled=true,AttributeName=ttl >/dev/null
    fi
fi

# --------------------------------------------------------------------------- #
echo "[4/7] Lambda function"
# --------------------------------------------------------------------------- #
BUILD_DIR="$REPO_ROOT/.build"
ZIP_PATH="$BUILD_DIR/$FUNCTION_NAME.zip"
mkdir -p "$BUILD_DIR"
rm -f "$ZIP_PATH"
(cd "$REPO_ROOT/lambda" && zip -q "$ZIP_PATH" lambda_function.py llm_providers.py openwebui_agent.py async_jobs.py)

# Forward only the runtime settings that are actually set. JSON (not the CLI
# shorthand) so URLs, commas and JSON values like AI_EXTRA_BODY survive intact.
ENV_JSON=$(DYNAMODB_TABLE="$TABLE_NAME" AI_JOBS_TABLE="$JOBS_TABLE" AI_WORKER_FUNCTION="$WORKER_NAME" python3 - <<'PY'
import json, os
names = """AI_PROVIDER AI_MODEL AI_BASE_URL AI_CHAT_PATH AI_API_KEY AI_API_KEY_SSM_PARAM
AI_AUTH_HEADER AI_TIMEOUT_SECONDS AI_MAX_TOKENS AI_MAX_TOKENS_PARAM AI_TEMPERATURE
AI_EXTRA_BODY AI_ALLOW_HTTP SYSTEM_PROMPT DYNAMODB_TABLE
OPENWEBUI_AGENT_MODE OPENWEBUI_WEB_SEARCH OPENWEBUI_SAVE_CHATS
OPENWEBUI_TOOL_IDS OPENWEBUI_SKILL_IDS OPENWEBUI_AGENT_POLL_SECONDS
SESSION_TTL_MINUTES MAX_HISTORY MAX_SPEECH_LENGTH PER_PERSON_HISTORY
LAMBDA_SAFETY_MARGIN_SECONDS ALEXA_SKILL_ID
AI_ASYNC_ENABLED AI_ASYNC_WAIT_SECONDS AI_WORKER_TIMEOUT_SECONDS AI_WORKER_AI_TIMEOUT_SECONDS AI_JOB_TTL_MINUTES
AI_JOBS_TABLE AI_WORKER_FUNCTION AI_DEBUG_HTTP_BODIES""".split()
print(json.dumps({"Variables": {n: os.environ[n] for n in names if os.environ.get(n)}}))
PY
)

if aws lambda get-function --region "$REGION" --function-name "$FUNCTION_NAME" >/dev/null 2>&1; then
    aws lambda update-function-code --region "$REGION" --function-name "$FUNCTION_NAME" \
        --zip-file "fileb://$ZIP_PATH" >/dev/null
    # A second update while the first is in progress fails with ResourceConflictException.
    aws lambda wait function-updated --region "$REGION" --function-name "$FUNCTION_NAME"
    aws lambda update-function-configuration --region "$REGION" --function-name "$FUNCTION_NAME" \
        --timeout "$LAMBDA_TIMEOUT" --environment "$ENV_JSON" >/dev/null
    aws lambda wait function-updated --region "$REGION" --function-name "$FUNCTION_NAME"
    echo "  updated"
else
    aws lambda create-function --region "$REGION" --function-name "$FUNCTION_NAME" \
        --runtime python3.12 --role "arn:aws:iam::${ACCOUNT_ID}:role/${ROLE_NAME}" \
        --handler lambda_function.lambda_handler --zip-file "fileb://$ZIP_PATH" \
        --timeout "$LAMBDA_TIMEOUT" --memory-size 256 --environment "$ENV_JSON" >/dev/null
    aws lambda wait function-active --region "$REGION" --function-name "$FUNCTION_NAME"
    echo "  created"
fi
if [ "${AI_ASYNC_ENABLED:-false}" = "true" ]; then
    if aws lambda get-function --region "$REGION" --function-name "$WORKER_NAME" >/dev/null 2>&1; then
        aws lambda update-function-code --region "$REGION" --function-name "$WORKER_NAME" \
            --zip-file "fileb://$ZIP_PATH" >/dev/null
        aws lambda wait function-updated --region "$REGION" --function-name "$WORKER_NAME"
        aws lambda update-function-configuration --region "$REGION" --function-name "$WORKER_NAME" \
            --timeout "$WORKER_TIMEOUT" --environment "$ENV_JSON" >/dev/null
        aws lambda wait function-updated --region "$REGION" --function-name "$WORKER_NAME"
    else
        aws lambda create-function --region "$REGION" --function-name "$WORKER_NAME" \
            --runtime python3.12 --role "arn:aws:iam::${ACCOUNT_ID}:role/${ROLE_NAME}" \
            --handler lambda_function.lambda_handler --zip-file "fileb://$ZIP_PATH" \
            --timeout "$WORKER_TIMEOUT" --memory-size 256 --environment "$ENV_JSON" >/dev/null
        aws lambda wait function-active --region "$REGION" --function-name "$WORKER_NAME"
    fi
fi
LAMBDA_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:function:${FUNCTION_NAME}"

# --------------------------------------------------------------------------- #
echo "[5/7] Alexa trigger"
# --------------------------------------------------------------------------- #
STATES_FILE="$REPO_ROOT/.ask/ask-states.json"
read_skill_id() {
    [ -f "$STATES_FILE" ] && python3 -c 'import json,sys
print(json.load(open(sys.argv[1]))["profiles"][sys.argv[2]].get("skillId",""))' \
        "$STATES_FILE" "$ASK_PROFILE" 2>/dev/null || true
}
SKILL_ID="${ALEXA_SKILL_ID:-$(read_skill_id)}"

add_alexa_permission() {  # $1 = statement id, $2 = skill id (optional)
    aws lambda remove-permission --region "$REGION" --function-name "$FUNCTION_NAME" \
        --statement-id "$1" >/dev/null 2>&1 || true
    aws lambda add-permission --region "$REGION" --function-name "$FUNCTION_NAME" \
        --statement-id "$1" --action lambda:InvokeFunction \
        --principal alexa-appkit.amazon.com ${2:+--event-source-token "$2"} >/dev/null
}

if [ -n "$SKILL_ID" ]; then
    add_alexa_permission alexa-skill "$SKILL_ID"
    echo "  restricted to $SKILL_ID"
else
    # First run: the skill doesn't exist yet, so allow Alexa generally until
    # step 7 replaces this with a skill-ID-restricted permission.
    add_alexa_permission alexa-skill-bootstrap
    echo "  temporary unrestricted permission (replaced in step 7)"
fi

# --------------------------------------------------------------------------- #
echo "[6/7] Skill package"
# --------------------------------------------------------------------------- #
# skill-package/ is a template; render the real Lambda ARN into .build/.
rm -rf "$BUILD_DIR/skill-package"
cp -R "$REPO_ROOT/skill-package" "$BUILD_DIR/skill-package"
python3 - "$BUILD_DIR/skill-package/skill.json" "$LAMBDA_ARN" <<'PY'
import sys
path, arn = sys.argv[1], sys.argv[2]
text = open(path).read()
assert "${LAMBDA_ARN}" in text, "skill.json must contain ${LAMBDA_ARN}"
open(path, "w").write(text.replace("${LAMBDA_ARN}", arn))
PY
(cd "$REPO_ROOT" && ask deploy --profile "$ASK_PROFILE")

# --------------------------------------------------------------------------- #
echo "[7/7] Lock down trigger"
# --------------------------------------------------------------------------- #
NEW_SKILL_ID="$(read_skill_id)"
if [ -z "$NEW_SKILL_ID" ]; then
    echo "WARNING: could not read skill ID from $STATES_FILE."
    echo "         Set ALEXA_SKILL_ID in deploy.env and re-run to restrict the trigger."
    exit 1
fi
add_alexa_permission alexa-skill "$NEW_SKILL_ID"
aws lambda remove-permission --region "$REGION" --function-name "$FUNCTION_NAME" \
    --statement-id alexa-skill-bootstrap >/dev/null 2>&1 || true

if [ "${ALEXA_SKILL_ID:-}" != "$NEW_SKILL_ID" ]; then
    # Enable the in-code applicationId check as well.
    ENV_JSON=$(python3 -c 'import json,sys
d=json.loads(sys.argv[1]); d["Variables"]["ALEXA_SKILL_ID"]=sys.argv[2]; print(json.dumps(d))' \
        "$ENV_JSON" "$NEW_SKILL_ID")
    aws lambda update-function-configuration --region "$REGION" --function-name "$FUNCTION_NAME" \
        --environment "$ENV_JSON" >/dev/null
    aws lambda wait function-updated --region "$REGION" --function-name "$FUNCTION_NAME"
fi

echo
echo "Done. Skill ID: $NEW_SKILL_ID"
echo "Add ALEXA_SKILL_ID=$NEW_SKILL_ID to deploy.env so future runs keep it."
echo "Then enable testing: Alexa Developer Console → Test → Development."
