"""Static deployment checks; integration still requires a real AWS account."""
from pathlib import Path
import json
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_deploy_scripts_package_worker_and_validate_shell():
    for script in ('full-deploy.sh', 'deploy-lambda.sh'):
        text = (ROOT / 'scripts' / script).read_text()
        assert 'async_jobs.py' in text
        subprocess.run(['bash', '-n', str(ROOT / 'scripts' / script)], check=True)


def test_async_resources_and_settings_in_deploy_script():
    text = (ROOT / 'scripts/full-deploy.sh').read_text()
    for term in ('AI_ASYNC_ENABLED', 'AI_ASYNC_WAIT_SECONDS', 'AI_WORKER_TIMEOUT_SECONDS',
                 'AI_WORKER_AI_TIMEOUT_SECONDS', 'AI_JOBS_TABLE', 'AI_WORKER_FUNCTION',
                 'dynamodb:UpdateItem', 'lambda:InvokeFunction', 'AttributeName=jobId,KeyType=RANGE'):
        assert term in text


def test_result_intent_in_both_locales():
    for locale in ('en-US', 'en-AU'):
        data = json.loads((ROOT / 'skill-package' / 'interactionModels' / 'custom' / (locale + '.json')).read_text())
        intents = data['interactionModel']['languageModel']['intents']
        result = [i for i in intents if i['name'] == 'GetResultIntent']
        assert len(result) == 1 and 'get the result' in result[0]['samples']
