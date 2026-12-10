# Alexa Private AI Skill

Talk to the AI assistant of your choice through Amazon Echo devices. The skill
("my agent") forwards your questions to any OpenAI-compatible chat API and
reads the answer back, keeping per-user conversation history for follow-ups.

Supported backends, selected with `AI_PROVIDER`:

- **Open WebUI** (self-hosted)
- **OpenAI** (ChatGPT models, via the API)
- **TensorX** (EU-hosted, OpenAI-compatible)
- **Hermes Agent** gateway (self-hosted)
- **Any other OpenAI-compatible server** (Ollama, LiteLLM, vLLM…)

**Architecture:**

```
Echo → Alexa Skill → AWS Lambda ──HTTPS──→ AI backend (cloud API or your own server)
                        │
                        └──→ DynamoDB (conversation history, auto-expires)
```

## Prerequisites

- AWS account (free tier works)
- Alexa Developer account
- AWS CLI (configured), ASK CLI (`ask configure`), `zip` and `python3` for the scripted deploy
- Access to one AI backend:
  - **OpenAI / TensorX:** an API key and a model ID
  - **Open WebUI / Hermes / other self-hosted:** the server must be reachable from AWS
    Lambda over HTTPS with a valid certificate — see [Self-hosted backends](#self-hosted-backends)

## Choosing an AI backend

The Lambda speaks the OpenAI Chat Completions format. Set `AI_PROVIDER` (required)
and the settings it needs:

| `AI_PROVIDER` | Endpoint called | Required | Notes |
|---|---|---|---|
| `openwebui` | `AI_BASE_URL` + `/api/chat/completions` | `AI_BASE_URL`, `AI_MODEL`, API key | Key from Open WebUI **Settings → Account → API keys**; model = Open WebUI model ID |
| `openai` (alias `chatgpt`) | `https://api.openai.com/v1/chat/completions` | `AI_MODEL`, API key | Uses an OpenAI **API** key (platform billing), not a ChatGPT subscription |
| `tensorx` | `https://api.tensorx.ai/v1/chat/completions` | `AI_MODEL`, API key | List model IDs with `GET https://api.tensorx.ai/v1/models` |
| `hermes` | `AI_BASE_URL` + `/v1/chat/completions` | `AI_BASE_URL` | Model defaults to `hermes-agent`; API key optional |
| `custom` | `AI_BASE_URL` + `AI_CHAT_PATH` | `AI_BASE_URL`, `AI_MODEL` | Any other OpenAI-compatible server |

Examples (`deploy.env`, or Lambda environment variables):

```bash
# TensorX
AI_PROVIDER=tensorx
AI_MODEL=<id from /v1/models>
AI_API_KEY_SSM_PARAM=/alexa-my-agent/api-key

# Open WebUI
AI_PROVIDER=openwebui
AI_BASE_URL=https://openwebui.example.com
AI_MODEL=<Open WebUI model ID>
AI_API_KEY_SSM_PARAM=/alexa-my-agent/api-key
```

### All settings

| Variable | Default | Purpose |
|---|---|---|
| `AI_PROVIDER` | – (required) | `openwebui`, `openai`, `tensorx`, `hermes` or `custom` |
| `AI_MODEL` | `hermes-agent` for hermes, otherwise required | Model ID |
| `AI_API_KEY_SSM_PARAM` | – | **Preferred.** Name of an SSM SecureString holding the API key |
| `AI_API_KEY` | – | Plain env-var key (simpler, less secure) |
| `AI_BASE_URL` | provider preset | Base URL; required for self-hosted providers, or to route a cloud provider via a proxy |
| `AI_CHAT_PATH` | provider preset | Path appended to the base URL |
| `AI_TIMEOUT_SECONDS` | `7` | HTTP timeout. Alexa waits ~8 s for a skill response, so keep this below the Lambda timeout |
| `AI_MAX_TOKENS` | `1024` | `0` to omit |
| `AI_MAX_TOKENS_PARAM` | `max_completion_tokens` for `openai`, else `max_tokens` | Request field name |
| `AI_TEMPERATURE` | omitted | Some reasoning models reject non-default temperature |
| `AI_AUTH_HEADER` | `Authorization` | Send the raw key in a different header instead of `Bearer` |
| `AI_EXTRA_BODY` | – | JSON object merged into every request, e.g. `{"reasoning_effort":"low"}` |
| `AI_ALLOW_HTTP` | `false` | Allow a plain `http://` endpoint |
| `SYSTEM_PROMPT` | built-in voice prompt | Applied per request (not stored), so changes take effect immediately |
| `DYNAMODB_TABLE` | `alexa-my-agent-sessions` | Conversation history table |
| `SESSION_TTL_MINUTES` | `10` | History expires after this much inactivity |
| `MAX_HISTORY` | `20` | Exchanges (question + answer) kept per user |
| `MAX_SPEECH_LENGTH` | `4000` | Spoken answers are cut at a sentence boundary (hard cap 7500) |
| `PER_PERSON_HISTORY` | `true` | Separate history per recognised voice profile (see [Conversations](#5-multi-turn-conversations)) |
| `ALEXA_SKILL_ID` | – | If set, requests from any other skill are rejected |
| `LAMBDA_SAFETY_MARGIN_SECONDS` | `1.0` | The AI call is cut short this long before the Lambda would time out, so Alexa can still speak an error |

## Quick deploy (scripted)

```bash
cp deploy.env.example deploy.env   # choose provider, model, region, API key
./scripts/full-deploy.sh           # safe to re-run
```

The script creates or updates the IAM role (including SSM read access when
`AI_API_KEY_SSM_PARAM` is set), stores the API key in SSM, creates the DynamoDB
table with TTL, deploys the Lambda with your settings, deploys the skill with
the correct Lambda ARN, and restricts the Alexa trigger to your skill ID.
After the first run, copy the printed `ALEXA_SKILL_ID` into `deploy.env`.

`skill-package/skill.json` is a template: `${LAMBDA_ARN}` is filled in at deploy
time into `.build/skill-package` (git-ignored), which is what `ask deploy` uploads.

The manual steps below are the equivalent, if you'd rather click through the consoles.

## 1. Create the Alexa Skill

1. Go to [Alexa Developer Console](https://developer.amazon.com/alexa/console/ask)
2. Click **Create Skill**
3. Name: `my agent`
4. Default language: **English (US)** (then add **English (AU)** under **Language settings** — Australian and New Zealand Echo devices use en-AU, and a skill only answers on devices whose language matches one of its locales)
5. Choose **Custom** model
6. Choose **Provision your own**
7. Click **Create skill**

### Interaction Model

1. In the left sidebar, go to **Interaction Model → JSON Editor**
2. Drag/drop or paste the contents of `skill-package/interactionModels/custom/en-US.json` (repeat for `en-AU.json` in the English (AU) model)
3. Click **Save Model**, then **Build Model**

To use a different invocation name, change `invocationName` (lowercase) in both
interaction models and the name/example phrases in `skill-package/skill.json`.

### Endpoint

1. Go to **Endpoint** in the left sidebar
2. Select **AWS Lambda ARN**
3. Note your **Skill ID** (you'll need it for the Lambda trigger)
4. Paste your Lambda ARN (see step 2). Use the same ARN in place of `${LAMBDA_ARN}` if you upload `skill.json` by hand
5. Save

## 2. Deploy AWS Lambda

### Create IAM Role

Create a role that Lambda can assume with these permissions:

- `AWSLambdaBasicExecutionRole`
- Custom inline policy for DynamoDB:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:DeleteItem"
      ],
      "Resource": "arn:aws:dynamodb:*:*:table/alexa-my-agent-sessions"
    }
  ]
}
```

- If you store the API key in SSM (`AI_API_KEY_SSM_PARAM`), also add:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "ssm:GetParameter",
      "Resource": "arn:aws:ssm:<region>:<account-id>:parameter/alexa-my-agent/api-key"
    },
    {
      "Effect": "Allow",
      "Action": "kms:Decrypt",
      "Resource": "*",
      "Condition": { "StringEquals": { "kms:ViaService": "ssm.<region>.amazonaws.com" } }
    }
  ]
}
```

  Create the parameter with:
  `aws ssm put-parameter --name /alexa-my-agent/api-key --type SecureString --value <key>`

### Create Lambda Function

1. Go to [AWS Lambda Console](https://console.aws.amazon.com/lambda)
2. Click **Create function**
3. Name: `alexa-my-agent-lambda`
4. Runtime: **Python 3.12**
5. Architecture: **x86_64**
6. Execution role: use the IAM role above
7. Click **Create function**
8. Under **Configuration → General configuration**, set the timeout to **10 seconds**

### Environment Variables

Add the variables for your chosen backend (see [Choosing an AI backend](#choosing-an-ai-backend)),
plus `DYNAMODB_TABLE` if you used a different table name.

### Add Alexa Trigger

1. In the Lambda designer, click **Add trigger**
2. Select **Alexa Skills Kit**
3. Paste your **Skill ID** from the Alexa Developer Console
4. Click **Add**

### Create DynamoDB Table

With AWS CLI configured:

```bash
./scripts/create-dynamodb-table.sh
```

Or manually in the [DynamoDB Console](https://console.aws.amazon.com/dynamodb):
- Table name: `alexa-my-agent-sessions`
- Partition key: `userId` (String)
- Enable TTL on attribute: `ttl`

### Deploy Code

```bash
./scripts/deploy-lambda.sh            # code only; reads FUNCTION_NAME/AWS_REGION from deploy.env
```

Or manually:
1. Zip `lambda/lambda_function.py` and `lambda/llm_providers.py`
2. In Lambda console, upload the zip under **Code → Upload from → .zip file**

## 3. Test the Skill

### In the Developer Console

1. Go to **Test** tab
2. Enable testing for this skill
3. Type or speak: `open my agent`
4. Then ask a question

### On Your Echo

1. Open the Alexa app on your phone
2. Go to **More → Skills & Games → Your Skills → Dev**
3. Find **my agent** and enable it
4. Say: **"Alexa, open my agent"**
5. Ask anything: **"What is the capital of France?"**

Or in one go: **"Alexa, ask my agent what is the capital of France"**.

## 4. Australia / New Zealand

The skill ships with `en-US` and `en-AU` locales and is distributed to US, AU and NZ.
`en-AU.json` is a copy of `en-US.json`; keep the two in sync when you change intents.
For lower latency from NZ/AU you can deploy the Lambda to `us-west-2` (Alexa's Far East
endpoint region) by setting `AWS_REGION=us-west-2` in `deploy.env`.

## 5. Multi-Turn Conversations

The skill keeps conversation history in DynamoDB, so:
- You can say **"Alexa, open my agent"** and continue previous conversations
- History auto-expires after 10 minutes of inactivity (configurable via `SESSION_TTL_MINUTES`)
- Say **"clear history"** or **"start over"** to reset (saying "stop" keeps history until the TTL expires)

History is keyed by Alexa's `userId`, which is unique per Amazon account **and** per skill,
so different accounts never see each other's conversations. Everyone in a household who
shares one Amazon account would otherwise share one history; to separate them:

1. In the Alexa Developer Console, open **Build → Tools → Skill Personalization** and enable it.
2. Have each person set up an Alexa voice profile in the Alexa app.
3. Leave `PER_PERSON_HISTORY=true` (the default). Recognised speakers get their own history;
   unrecognised voices fall back to the account-level history.

The Lambda logs only a 12-character hash of the history key, never the raw `userId`.

## Self-hosted backends

For Open WebUI, Hermes or another server on your own network, Lambda must reach it
over the internet with a publicly trusted TLS certificate:

- A DNS name pointing at your public IP (for example a DuckDNS domain)
- Router port-forwarding to the host running a reverse proxy
- A reverse proxy with TLS (for example Caddy or nginx with Let's Encrypt) in front of the backend
- Set `AI_BASE_URL` to the public HTTPS address, e.g. `https://your-domain.duckdns.org:8443`

Check it from outside your network before deploying:

```bash
curl -H "Authorization: Bearer <key>" https://your-domain.example/<chat path> \
     -H "Content-Type: application/json" \
     -d '{"model":"<model>","messages":[{"role":"user","content":"hi"}]}'
```

Exposing a self-hosted AI server to the internet makes it reachable by anyone:
require an API key on the backend (Open WebUI does by default) and keep it patched.

## Troubleshooting

| Issue | Fix |
|-------|-----|
| "There was a problem with the requested skill's response" | Check CloudWatch Logs for the Lambda function |
| Cold-start `ConfigError` in CloudWatch | A required `AI_*` variable is missing (including `AI_PROVIDER`); the message names it |
| "I can't reach the AI service" | Self-hosted: verify the `curl` check above from outside your network. Cloud: check `AI_BASE_URL` overrides |
| "…rejected my credentials" | Wrong or expired API key, or `AI_AUTH_HEADER` doesn't match what the backend expects |
| "…couldn't find that model or endpoint" | Wrong `AI_MODEL`, or wrong `AI_BASE_URL`/`AI_CHAT_PATH` |
| `AccessDeniedException` on SSM at cold start | Role is missing the SSM/KMS policy above, or `AI_API_KEY_SSM_PARAM` has the wrong name/region |
| Lambda timeout / "that took too long" | Lambda timeout should be 10s; keep `AI_TIMEOUT_SECONDS` below it and use a faster model / lower `AI_MAX_TOKENS` |
| No session memory | Verify DynamoDB table exists and Lambda IAM role has the DynamoDB permissions |
| Long responses cut off | `MAX_SPEECH_LENGTH` truncates at 4000 chars (capped at 7500 — Alexa rejects speech over 8000); adjust env var, `AI_MAX_TOKENS`, or ask for shorter answers |

## Tests

```bash
pip install pytest
pytest
```

The tests need no AWS account or network: DynamoDB is replaced with an in-memory
table and the AI backend with a local mock server.

## Project Structure

```
alexa-private-ai/
├── lambda/
│   ├── lambda_function.py   # Main Lambda handler
│   ├── llm_providers.py     # AI backend selection (AI_PROVIDER)
│   └── requirements.txt     # Python deps (boto3 is built-in)
├── skill-package/
│   ├── skill.json           # Skill manifest template (${LAMBDA_ARN})
│   └── interactionModels/
│       └── custom/
│           ├── en-US.json   # Voice interaction model
│           └── en-AU.json   # Copy for Australia / New Zealand
├── scripts/
│   ├── full-deploy.sh       # Re-runnable end-to-end deploy (reads deploy.env)
│   ├── create-dynamodb-table.sh
│   └── deploy-lambda.sh     # Code-only update
├── tests/                   # pytest suite (no AWS/network needed)
├── deploy.env.example
└── README.md
```

## TODO / Future

- [ ] Add AudioPlayer support for responses > 90 seconds
- [ ] Support multiple languages
- [ ] Add card output for Alexa app display
- [ ] Whisper audio forwarding for higher-quality STT
- [ ] Home Assistant integration for smart home context

## Open WebUI native agent mode (optional)

For Open WebUI Workspace Tools and built-in web search, the ordinary non-streaming
Chat Completions API is insufficient. This opt-in mode uses Open WebUI's saved-chat
native tool loop: create a temporary chat, start a streaming run, poll until complete,
read the answer, and delete the temporary chat. It keeps DynamoDB as the only
conversation-history store across Alexa turns.

```bash
AI_PROVIDER=openwebui
AI_BASE_URL=https://your-openwebui-host
AI_MODEL=your-model-id
OPENWEBUI_AGENT_MODE=true
OPENWEBUI_WEB_SEARCH=true
OPENWEBUI_TOOL_IDS=your_workspace_tool_id
```

Get tool IDs using an Open WebUI API key:

```bash
curl -s -H "Authorization: Bearer $OWUI_KEY" \
  "$OWUI_URL/api/v1/tools/" | jq '.[] | {id, name}'
```

The key must belong to an Open WebUI user permitted to use web search and the
selected Workspace Tools. Set Function Calling to **Native** on the model.
Model default tools and default features are not automatically copied into API
requests; explicitly list the tool IDs and enable web search above.

**Latency limitation:** Open WebUI may need several LLM/tool rounds. Alexa's
short response deadline still applies, so a seven-second AI budget can time out.
If it does, the skill speaks a timeout message; it cannot deliver the answer later.
Temporary chats are deleted on success or ordinary failure, but may remain if
the deadline is exhausted or Lambda is terminated. Consider periodic cleanup.

Disable agent mode with `OPENWEBUI_AGENT_MODE=false` to restore the existing
fast, non-streaming completion path. Other providers are unchanged.

Reference: https://docs.openwebui.com/reference/server-side-tool-calling

## Credits

Based on [nickcoury/alexa-private-ai](https://github.com/nickcoury/alexa-private-ai),
originally built for the Hermes Agent gateway.

### Retain Open WebUI agent chats and inspect timings

Set `OPENWEBUI_SAVE_CHATS=true` in `deploy.env` and run
`./scripts/full-deploy.sh`. Each Alexa request then retains its own Open WebUI
chat for the API-key user. This is intended for debugging; saved chats may
contain personal questions and tool results. Set the option to `false` again
when finished. Previously saved chats are not automatically deleted.

CloudWatch logs show timings for `create_chat`, `start_agent`, `poll_runs`,
`read_chat`, and `delete_chat` (when enabled), plus total agent duration and
remaining time budget. They do not log prompts, keys, chat IDs or responses.
A timeout close to `AI_TIMEOUT_SECONDS` usually means the shared agent
budget has been exhausted, not necessarily a TCP connection failure.

## Optional asynchronous responses (all AI providers)

Set `AI_ASYNC_ENABLED=true` to use a separate background Lambda for **any**
provider (`openwebui`, `openai`, `tensorx`, `hermes`, or `custom`). Each request
starts in a background worker, and the Alexa Lambda waits briefly for a fast
answer. If the job is still running, Alexa says to ask for the result later.
Say **"Alexa, ask my agent to get the result"** after a moment. A single active
or unread job is allowed per Alexa user/recognised voice profile. New questions
while a job is pending return its status rather than silently replacing it.

```bash
AI_ASYNC_ENABLED=true
AI_ASYNC_WAIT_SECONDS=4.5
AI_WORKER_TIMEOUT_SECONDS=60
AI_WORKER_AI_TIMEOUT_SECONDS=55
AI_JOB_TTL_MINUTES=30
```

Run `./scripts/full-deploy.sh` to create `alexa-my-agent-jobs` (DynamoDB),
`alexa-my-agent-worker` (Lambda), and the necessary IAM permissions. This is
an **opt-in** feature; `AI_ASYNC_ENABLED=false` preserves synchronous behavior.
The worker uses the same provider settings and Open WebUI tools as the existing
Lambda. A job's result is added to conversation history when Alexa delivers it.
The pending message is not added to history. Background jobs store prompts and
answers in DynamoDB until TTL expiry; TTL deletion is eventually consistent.

**Limitations:** Alexa cannot spontaneously speak the finished result. You must
ask for it again. Worker retries do not rerun an already-claimed job; if a
worker is killed, its deadline marks the job failed on the next status check.
An unexpected interruption between result delivery and history persistence
can leave a delivered answer out of history. This design is intended for a
single private user/household and should be validated in a development skill
before relying on it.

### Open WebUI skills and system parameters

For native agent mode, optionally set `OPENWEBUI_SKILL_IDS` to a comma-separated
list of Open WebUI **skill IDs** (distinct from Workspace Tool IDs). For example:

```bash
OPENWEBUI_TOOL_IDS=metlink_public_transport
OPENWEBUI_SKILL_IDS=metlink-transport
```

The native agent request includes `skill_ids` and `params.system`, populated
from the first system message. The system message is also retained in
`messages` to match the browser request structure. These fields are used only
for Open WebUI native agent mode, not for other providers.
