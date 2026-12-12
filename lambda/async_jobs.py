"""Provider-independent asynchronous job persistence and execution.

Jobs have their own DynamoDB table (userId HASH, jobId RANGE). A worker uses a
conditional claim; retries do not trigger a second paid model call. Results are
kept until acknowledged by Alexa or TTL cleanup. No Alexa access tokens stored.
"""
import hashlib
import json
import logging
import os
import time

import boto3
from botocore.exceptions import ClientError

log = logging.getLogger(__name__)
TABLE = boto3.resource("dynamodb").Table(os.environ.get("AI_JOBS_TABLE", "alexa-my-agent-jobs"))
WORKER_NAME = os.environ.get("AI_WORKER_FUNCTION", "alexa-my-agent-worker")
WAIT = float(os.environ.get("AI_ASYNC_WAIT_SECONDS", "4.5"))
WORKER_TIMEOUT = int(os.environ.get("AI_WORKER_TIMEOUT_SECONDS", "60"))
TTL_MINUTES = int(os.environ.get("AI_JOB_TTL_MINUTES", "30"))


def _conditional(exc):
    return isinstance(exc, ClientError) and exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


def job_id(request_id):
    # Stable for duplicate Alexa delivery, and lexically sortable by time only
    # when timestamp prefix is provided separately (we query by createdAt index-free).
    return hashlib.sha256(request_id.encode()).hexdigest()


def get(user_id, jid):
    return TABLE.get_item(Key={"userId": user_id, "jobId": jid}, ConsistentRead=True).get("Item")


def latest(user_id):
    # One active job per user; Query is bounded to recent jobs via the sort key
    # for now use the latest pointer in the conversation's job table.
    item = TABLE.get_item(Key={"userId": user_id, "jobId": "LATEST"}, ConsistentRead=True).get("Item")
    return get(user_id, item["currentJobId"]) if item else None


def submit(user_id, request_id, messages, model):
    """Create one job. Never overwrite an active or unread result."""
    current = latest(user_id)
    if current and status(current) in ("pending", "running", "completed") and not current.get("delivered"):
        return current, False
    jid = job_id(request_id)
    existing = get(user_id, jid)
    if existing:
        return existing, False
    now = int(time.time())
    item = {"userId": user_id, "jobId": jid, "status": "pending", "createdAt": now,
            "ttl": now + TTL_MINUTES * 60, "deadline": now + WORKER_TIMEOUT + 30,
            "messages": messages, "model": model, "delivered": False}
    try:
        TABLE.put_item(Item=item, ConditionExpression="attribute_not_exists(jobId)")
    except ClientError as exc:
        if not _conditional(exc):
            raise
        return get(user_id, jid), False
    TABLE.put_item(Item={"userId": user_id, "jobId": "LATEST", "currentJobId": jid,
                         "ttl": now + TTL_MINUTES * 60})
    return item, True


def dispatch(user_id, jid):
    payload = json.dumps({"type": "async_worker", "userId": user_id, "jobId": jid}).encode()
    response = boto3.client("lambda").invoke(FunctionName=WORKER_NAME,
                                               InvocationType="Event", Payload=payload)
    if response.get("StatusCode") != 202:
        raise RuntimeError("Worker invocation not accepted")


def update_failed(user_id, jid, reason="The AI request failed. Please try again."):
    TABLE.update_item(Key={"userId": user_id, "jobId": jid},
                      UpdateExpression="SET #s=:s, #result=:r",
                      ExpressionAttributeNames={"#s": "status", "#result": "result"},
                      ConditionExpression="#s IN (:p,:rstatus)",
                      # Never overwrite completed results.
                      ExpressionAttributeValues={":s": "failed", ":r": reason,
                          ":p": "pending", ":rstatus": "running"})


def status(job):
    if not job:
        return "missing"
    if job["status"] in ("pending", "running") and int(job["deadline"]) < time.time():
        return "failed"
    return job["status"]


def deliver(user_id, jid):
    """Claim a completed answer once. Returns True only for first delivery."""
    try:
        TABLE.update_item(Key={"userId": user_id, "jobId": jid},
                          UpdateExpression="SET delivered=:yes",
                          ConditionExpression="#s=:done AND delivered=:no",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":yes": True, ":no": False, ":done": "completed"})
        return True
    except ClientError as exc:
        if _conditional(exc):
            return False
        raise


def worker(event, context):
    from llm_providers import ChatClient, LLMConfig, to_speech
    user_id, jid = event["userId"], event["jobId"]
    item = get(user_id, jid)
    if not item:
        raise ValueError("Unknown job")
    try:
        TABLE.update_item(Key={"userId": user_id, "jobId": jid},
                          UpdateExpression="SET #s=:running",
                          ConditionExpression="#s=:pending",
                          ExpressionAttributeNames={"#s": "status"},
                          ExpressionAttributeValues={":running": "running", ":pending": "pending"})
    except ClientError as exc:
        if _conditional(exc):
            return {"skipped": True}
        raise
    try:
        cfg = LLMConfig.from_env()
        remaining = max(1, min(float(os.environ.get("AI_WORKER_AI_TIMEOUT_SECONDS", str(WORKER_TIMEOUT - 3))),
                               context.get_remaining_time_in_millis() / 1000 - 3))
        result = to_speech(ChatClient(cfg).complete(item["messages"], timeout=remaining),
                           min(int(os.environ.get("MAX_SPEECH_LENGTH", "4000")), 7500))
        TABLE.update_item(Key={"userId": user_id, "jobId": jid},
                          UpdateExpression="SET #s=:done, #result=:result, completedAt=:now",
                          ConditionExpression="#s=:running",
                          ExpressionAttributeNames={"#s": "status", "#result": "result"},
                          ExpressionAttributeValues={":done": "completed", ":running": "running",
                                                     ":result": result, ":now": int(time.time())})
    except Exception:
        log.exception("Async worker failed (message content not logged)")
        try:
            update_failed(user_id, jid)
        except ClientError:
            log.exception("Failed to mark job failed")
    return {"processed": True}
