"""Async job state tests use an in-memory DynamoDB stub; no AWS calls."""
import importlib
import sys
import types
import pytest
from botocore.exceptions import ClientError


def conditional():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "condition"}}, "UpdateItem")


class Table:
    def __init__(self):
        self.items = {}
        self.claims = 0

    def get_item(self, Key, **kw):
        item = self.items.get((Key['userId'], Key['jobId']))
        return {'Item': dict(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None):
        key = (Item['userId'], Item['jobId'])
        if ConditionExpression and key in self.items:
            raise conditional()
        self.items[key] = dict(Item)

    def update_item(self, Key, UpdateExpression, ExpressionAttributeValues, **kw):
        item = self.items[(Key['userId'], Key['jobId'])]
        vals = ExpressionAttributeValues
        if 'delivered=:yes' in UpdateExpression:
            if item['status'] != 'completed' or item['delivered']:
                raise conditional()
            item['delivered'] = True
        elif UpdateExpression == 'SET #s=:running':
            if item['status'] != 'pending':
                raise conditional()
            item['status'] = 'running'
            self.claims += 1
        elif ':done' in vals:
            if item['status'] != 'running':
                raise conditional()
            item.update(status='completed', result=vals[':result'], completedAt=vals[':now'])
        else:
            if item['status'] not in ('pending', 'running'):
                raise conditional()
            item.update(status='failed', result=vals[':r'])


@pytest.fixture
def jobs(monkeypatch):
    table = Table()
    boto3 = types.ModuleType('boto3')
    boto3.resource = lambda name: types.SimpleNamespace(Table=lambda name: table)
    calls = []
    boto3.client = lambda name: types.SimpleNamespace(invoke=lambda **kw: calls.append(kw) or {'StatusCode': 202})
    monkeypatch.setitem(sys.modules, 'boto3', boto3)
    sys.modules.pop('async_jobs', None)
    sys.path.insert(0, __import__('os').path.abspath('lambda'))
    mod = importlib.import_module('async_jobs')
    yield mod, table, calls
    sys.modules.pop('async_jobs', None)


def test_submit_duplicate_and_user_isolation(jobs):
    m, t, calls = jobs
    msgs = [{'role':'user','content':'hello'}]
    a, created = m.submit('alice', 'req1', msgs, 'model')
    assert created and a['status'] == 'pending'
    again, created = m.submit('alice', 'req1', msgs, 'model')
    assert not created and again['jobId'] == a['jobId']
    other, created = m.submit('bob', 'req2', msgs, 'model')
    assert created and other['jobId'] != a['jobId']
    assert m.latest('alice')['userId'] == 'alice'
    m.dispatch('alice', a['jobId'])
    assert calls[0]['InvocationType'] == 'Event'
    assert b'hello' not in calls[0]['Payload']


def test_completed_job_delivered_once(jobs):
    m, t, _ = jobs
    job, _ = m.submit('alice','req1',[{'role':'user','content':'hi'}],'m')
    t.items[('alice',job['jobId'])].update(status='completed', result='answer')
    assert m.deliver('alice',job['jobId']) is True
    assert m.deliver('alice',job['jobId']) is False
    assert m.submit('alice','req2',[{'role':'user','content':'next'}],'m')[1]


def test_pending_job_blocks_new_question_and_stale_job_fails(jobs):
    m,t,_ = jobs
    job,_ = m.submit('alice','req1',[{'role':'user','content':'hi'}],'m')
    second,created=m.submit('alice','req2',[{'role':'user','content':'next'}],'m')
    assert not created and second['jobId']==job['jobId']
    t.items[('alice',job['jobId'])]['deadline']=0
    assert m.status(m.latest('alice')) == 'failed'
    assert m.submit('alice','req3',[{'role':'user','content':'retry'}],'m')[1]


def test_worker_claims_once_and_runs_provider(jobs, monkeypatch):
    m,t,_ = jobs
    job,_ = m.submit('alice','req1',[{'role':'user','content':'hi'}],'m')
    import llm_providers as lp
    monkeypatch.setattr(lp.LLMConfig,'from_env',classmethod(lambda cls: types.SimpleNamespace(timeout=7,agent_mode=False)))
    monkeypatch.setattr(lp.ChatClient,'complete',lambda self, messages, timeout=None: 'Answer')
    ctx=types.SimpleNamespace(get_remaining_time_in_millis=lambda: 60000)
    assert m.worker({'userId':'alice','jobId':job['jobId']},ctx)['processed']
    assert m.latest('alice')['result']=='Answer'
    assert m.worker({'userId':'alice','jobId':job['jobId']},ctx)=={'skipped':True}
    assert t.claims == 1

def test_handler_async_pending_then_result(load_handler, jobs, monkeypatch):
    from conftest import make_event, speech
    m,t,calls = jobs
    lf = load_handler(AI_ASYNC_ENABLED='true')
    from conftest import FakeTable
    lf.table = FakeTable()
    # Async jobs imported via sys.modules; worker dispatch is mocked by fixture.
    event = make_event('ChatIntent', 'find news')
    event['request']['requestId'] = 'r-123'
    monkeypatch.setattr(m, 'WAIT', 0)
    pending = lf.lambda_handler(event, None)
    assert 'still working' in speech(pending)
    assert len(calls) == 1
    job = m.latest('amzn1.ask.account.A')
    t.items[('amzn1.ask.account.A',job['jobId'])].update(status='completed', result='Three headlines.')
    answer = lf.lambda_handler(make_event('GetResultIntent'), None)
    assert 'Three headlines' in speech(answer)
    assert len(lf.get_session_history('amzn1.ask.account.A')) == 2
    again = lf.lambda_handler(make_event('GetResultIntent'), None)
    assert 'already received' in speech(again)

def test_worker_failure_is_recorded(jobs, monkeypatch):
    m,t,_ = jobs
    job,_ = m.submit('alice','bad',[{'role':'user','content':'hi'}],'m')
    import llm_providers as lp
    monkeypatch.setattr(lp.LLMConfig,'from_env',classmethod(lambda cls: types.SimpleNamespace(timeout=7,agent_mode=False)))
    def broken(*args, **kwargs):
        raise RuntimeError('backend unavailable')
    monkeypatch.setattr(lp.ChatClient,'complete',broken)
    ctx=types.SimpleNamespace(get_remaining_time_in_millis=lambda: 60000)
    m.worker({'userId':'alice','jobId':job['jobId']},ctx)
    assert m.latest('alice')['status']=='failed'
    assert m.submit('alice','retry',[{'role':'user','content':'again'}],'m')[1]


def test_handler_reports_failed_and_pending_jobs(load_handler, jobs, monkeypatch):
    from conftest import make_event, speech, FakeTable
    m,t,_ = jobs
    lf=load_handler(AI_ASYNC_ENABLED='true')
    lf.table=FakeTable()
    job,_=m.submit('alice','r1',[{'role':'user','content':'q'}],'m')
    monkeypatch.setattr(lf,'get_user_id',lambda event: 'alice')
    assert 'still working' in speech(lf.lambda_handler(make_event('GetResultIntent'),None))
    t.items[('alice',job['jobId'])]['deadline']=0
    assert "didn't complete" in speech(lf.lambda_handler(make_event('GetResultIntent'),None))
