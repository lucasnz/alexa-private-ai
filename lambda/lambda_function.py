import hashlib
import json
import os
import time
import boto3

from llm_providers import ChatClient, LLMConfig, LLMError, to_speech

# Backend selected by AI_PROVIDER (openwebui | openai | tensorx | hermes | custom).
# Validated at cold start so mis-configuration fails loudly in CloudWatch.
LLM = ChatClient(LLMConfig.from_env())
print(f"LLM provider={LLM.cfg.provider} url={LLM.cfg.url} model={LLM.cfg.model}")
ASYNC_ENABLED = os.environ.get('AI_ASYNC_ENABLED', 'false').lower() == 'true'
SESSION_TTL_MINUTES = int(os.environ.get('SESSION_TTL_MINUTES', '10'))
MAX_HISTORY = int(os.environ.get('MAX_HISTORY', '20'))
MAX_SPEECH_LENGTH = min(int(os.environ.get('MAX_SPEECH_LENGTH', '4000')), 7500)
SKILL_ID = os.environ.get('ALEXA_SKILL_ID')  # optional defence in depth
# Separate history per recognised voice profile (needs Skill Personalization enabled).
PER_PERSON_HISTORY = os.environ.get('PER_PERSON_HISTORY', 'true').lower() == 'true'
# Seconds kept in reserve so we can still speak an error before Lambda times out.
LAMBDA_SAFETY_MARGIN = float(os.environ.get('LAMBDA_SAFETY_MARGIN_SECONDS', '1.0'))

dynamodb = boto3.resource('dynamodb')
table = dynamodb.Table(os.environ.get('DYNAMODB_TABLE', 'alexa-my-agent-sessions'))

SYSTEM_PROMPT = os.environ.get(
    'SYSTEM_PROMPT',
    'You are a helpful assistant accessed via Alexa voice. '
    'Keep responses concise but informative. Avoid markdown, bullet points, '
    'and special formatting that does not translate well to spoken audio. '
    'Use natural conversational language.'
)


def lambda_handler(event, context):
    if event.get('type') == 'async_worker':
        from async_jobs import worker
        return worker(event, context)
    request_type = event['request']['type']
    intent = event['request'].get('intent', {}).get('name')
    # Don't log the raw event: it contains user IDs, API access tokens and the query.
    # A short one-way hash of the history key still lets you correlate one user's
    # requests in CloudWatch without storing the identifier itself.
    print(json.dumps({'type': request_type, 'intent': intent,
                      'user': _log_id(get_user_id(event))}))

    if SKILL_ID and _application_id(event) != SKILL_ID:
        raise ValueError('Invalid applicationId')

    if request_type == 'LaunchRequest':
        return handle_launch(event)
    elif request_type == 'IntentRequest':
        return handle_intent(event, context)
    elif request_type == 'SessionEndedRequest':
        return handle_session_end(event)
    else:
        return build_response("Sorry, I didn't understand that.", end_session=True)


def get_user_id(event):
    """Key for conversation history.

    Alexa's userId is unique per Amazon account *and* per skill, so different
    households never share context. When PER_PERSON_HISTORY is on and Alexa has
    recognised the speaker's voice profile, the personId is appended so members
    of the same household get separate histories too. Unrecognised speakers
    fall back to the account-level history.
    """
    session = event.get('session', {})
    system = event.get('context', {}).get('System', {})
    user_id = (session.get('user', {}).get('userId')
               or system.get('user', {}).get('userId')
               or session.get('sessionId', 'anonymous'))
    person_id = system.get('person', {}).get('personId')
    if PER_PERSON_HISTORY and person_id:
        return f"{user_id}#{person_id}"
    return user_id


def _application_id(event):
    return (event.get('session', {}).get('application', {}).get('applicationId')
            or event.get('context', {}).get('System', {}).get('application', {}).get('applicationId'))


def _log_id(user_id):
    return hashlib.sha256(user_id.encode()).hexdigest()[:12]


def _llm_timeout(context):
    """Never wait longer than the Lambda has left (minus a margin to reply)."""
    if context is None:
        return None
    remaining = context.get_remaining_time_in_millis() / 1000 - LAMBDA_SAFETY_MARGIN
    return max(1.0, min(LLM.cfg.timeout, remaining))


def handle_launch(event):
    user_id = get_user_id(event)
    history = get_session_history(user_id)
    
    if history:
        speech = "Welcome back to my agent. What would you like to continue with?"
    else:
        speech = "Welcome to my agent. What would you like to ask?"
    
    return build_response(speech, reprompt="What would you like to ask?", end_session=False)


def handle_intent(event, context=None):
    intent_name = event['request']['intent']['name']
    user_id = get_user_id(event)

    if intent_name in ('AMAZON.CancelIntent', 'AMAZON.StopIntent'):
        # Keep history so "Welcome back" works; ClearHistoryIntent / TTL reset it.
        return build_response("Goodbye.", end_session=True)

    if intent_name == 'AMAZON.HelpIntent':
        return build_response(
            "You can ask me anything. "
            "For example, say explain quantum computing, or what is the tallest mountain. "
            "Say stop when you're done.",
            reprompt="What would you like to know?",
            end_session=False
        )

    if intent_name == 'GetResultIntent' and ASYNC_ENABLED:
        return _async_result(user_id)

    if intent_name == 'AMAZON.RepeatIntent':
        last = next((m['content'] for m in reversed(get_session_history(user_id))
                     if m['role'] == 'assistant'), None)
        return build_response(
            last or "There's nothing to repeat yet. What would you like to ask?",
            reprompt="Anything else you'd like to know?",
            end_session=False
        )

    if intent_name == 'ClearHistoryIntent':
        if ASYNC_ENABLED:
            from async_jobs import latest, status
            current = latest(user_id)
            if current and status(current) in ('pending', 'running'):
                return build_response("I'm still working on a request. Please get its result before clearing history.", end_session=False)
        clear_session(user_id)
        return build_response(
            "Conversation history cleared. What would you like to talk about?",
            reprompt="What would you like to talk about?",
            end_session=False
        )

    if intent_name == 'AMAZON.FallbackIntent':
        return build_response(
            "I didn't catch that. Could you rephrase?",
            reprompt="What would you like to ask?",
            end_session=False
        )

    # Main chat intent
    slots = event['request']['intent'].get('slots', {})
    query = slots.get('query', {}).get('value', '')

    # Alexa may classify an explicit result command as ChatIntent because
    # AMAZON.SearchQuery accepts broad free-text utterances. Handle these
    # commands locally before creating an asynchronous AI job.
    if ASYNC_ENABLED and isinstance(query, str):
        import re
        normalized = re.sub(r"[?.!]+$", "", " ".join(query.casefold().split())).strip()
        if normalized in {
            "for the result", "to get the result", "get the result", "get my result",
            "for the answer", "to get the answer", "get the answer",
            "give me the result", "retrieve the result", "retrieve my answer",
            "check my request", "check the result", "is my answer ready",
            "is the result ready", "what did you find",
        }:
            return _async_result(user_id)

    if not query:
        # Slot is empty - delegate to Alexa's dialog model for elicitation
        dialog_state = event['request'].get('dialogState', '')
        if dialog_state and dialog_state != 'COMPLETED':
            return {
                'version': '1.0',
                'sessionAttributes': {},
                'response': {
                    'directives': [
                        {
                            'type': 'Dialog.Delegate'
                        }
                    ],
                    'shouldEndSession': False
                }
            }
        return build_response(
            "What would you like to know?",
            reprompt="What would you like to ask?",
            end_session=False
        )

    history = get_session_history(user_id)
    if ASYNC_ENABLED:
        return _async_question(event, context, user_id, query, history)
    history.append({'role': 'user', 'content': query})

    try:
        messages = [{'role': 'system', 'content': SYSTEM_PROMPT}] + history
        response_text = to_speech(LLM.complete(messages, timeout=_llm_timeout(context)),
                                  MAX_SPEECH_LENGTH)
        # Store the cleaned text so later turns don't re-feed <think> blocks or markdown.
        history.append({'role': 'assistant', 'content': response_text})
        save_session(user_id, history)

        return build_response(
            response_text,
            reprompt="Anything else you'd like to know?",
            end_session=False
        )
    except LLMError as e:
        print(f"Error calling {LLM.cfg.provider}: {e}")
        return build_response(
            e.spoken + " Please try again in a moment.",
            reprompt="Would you like to try again?",
            end_session=False
        )
    except Exception as e:
        print(f"Error calling {LLM.cfg.provider}: {e!r}")
        return build_response(
            "Sorry, I'm having trouble connecting right now. Please try again in a moment.",
            reprompt="Would you like to try again?",
            end_session=False
        )




def _async_result(user_id, job=None):
    from async_jobs import result_job, status, deliver
    job = job or result_job(user_id)
    state = status(job)
    if state == 'missing':
        speech = "There's no outstanding request."
    elif state in ('pending', 'running'):
        speech = "I'm still working on that. Ask me for the result shortly."
    elif state == 'failed':
        speech = "That request didn't complete. Please ask me again."
    elif not job.get('historyCommitted'):
        speech = "I'm finishing that answer. Ask me again shortly."
    elif job.get('delivered'):
        speech = "You've already received that answer. Ask me another question."
    elif deliver(user_id, job['jobId']):
        # History was committed transactionally by the worker.
        speech = job['result']
    else:
        speech = "You've already received that answer."
    return build_response(speech, reprompt="Anything else?", end_session=False)


def _async_question(event, context, user_id, query, history):
    from async_jobs import submit, dispatch, get, status, update_failed, job_id, WAIT
    request_id = event['request'].get('requestId')
    if not request_id:
        return build_response("I couldn't identify that request. Please try again.", end_session=False)
    messages = [{'role': 'system', 'content': SYSTEM_PROMPT}] + history + [{'role': 'user', 'content': query}]
    try:
        job, created = submit(user_id, request_id, messages, LLM.cfg.model)
        if not created:
            if job['jobId'] != job_id(request_id):
                return _async_result(user_id, job)
        else:
            try:
                dispatch(user_id, job['jobId'])
            except Exception:
                try:
                    update_failed(user_id, job['jobId'])
                except Exception:
                    pass
                raise
        deadline = time.monotonic() + WAIT
        if context is not None:
            deadline = min(deadline, time.monotonic() + max(0, context.get_remaining_time_in_millis()/1000 - LAMBDA_SAFETY_MARGIN))
        while time.monotonic() < deadline:
            job = get(user_id, job['jobId'])
            if status(job) not in ('pending', 'running'):
                return _async_result(user_id, job)
            time.sleep(min(.25, max(0, deadline - time.monotonic())))
        return build_response("I'm still working on that. Ask me for the result shortly.", end_session=False)
    except Exception as exc:
        print('Async job error:', type(exc).__name__)
        return build_response("I couldn't start that request. Please try again.", end_session=False)


def handle_session_end(event):
    user_id = get_user_id(event)
    # Optionally clear on session end, but we keep it for cross-session continuity
    # clear_session(user_id)
    return {}


def get_session_history(user_id):
    try:
        result = table.get_item(Key={'userId': user_id})
        # The system prompt is added per request, never stored, so SYSTEM_PROMPT
        # changes take effect immediately.
        return result.get('Item', {}).get('history', [])
    except Exception as e:
        print(f"Error getting session: {e}")
        return []


def save_session(user_id, history):
    ttl = int(time.time()) + (SESSION_TTL_MINUTES * 60)
    # Keep the last MAX_HISTORY exchanges (user + assistant pairs)
    if len(history) > MAX_HISTORY * 2:
        history = history[-MAX_HISTORY * 2:]

    try:
        table.put_item(
            Item={
                'userId': user_id,
                'history': history,
                'ttl': ttl,
                'updatedAt': int(time.time())
            }
        )
    except Exception as e:
        print(f"Error saving session: {e}")


def clear_session(user_id):
    try:
        table.delete_item(Key={'userId': user_id})
    except Exception as e:
        print(f"Error clearing session: {e}")


def build_response(speech_text, reprompt=None, end_session=False):
    # Basic SSML escaping
    safe_text = speech_text.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')

    response = {
        'version': '1.0',
        'sessionAttributes': {},
        'response': {
            'outputSpeech': {
                'type': 'SSML',
                'ssml': f'<speak>{safe_text}</speak>'
            },
            'shouldEndSession': end_session
        }
    }

    if reprompt and not end_session:
        safe_reprompt = reprompt.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
        response['response']['reprompt'] = {
            'outputSpeech': {
                'type': 'SSML',
                'ssml': f'<speak>{safe_reprompt}</speak>'
            }
        }

    return response
