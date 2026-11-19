from visual_style_agent.domain import AgentConfig
from visual_style_agent.model_budget import ModelLedger
from visual_style_agent.scheduler import Scheduler
from visual_style_agent.worker import Worker
from test_queue import submit
from test_v4_learning import policy


def test_twenty_brands_one_exhausted_budget_restart_and_no_leaked_leases(tmp_path):
    queue=Scheduler(tmp_path/'data');worker=Worker(queue.store.root)
    try:
        blocked=submit(queue,['mock://catalog/Blocked/shoes/one'],config=AgentConfig(
            learning_only=True,limits={'image_calls':0},total_token_limit=100,
            model_budget=policy()).model_dump())
        others=submit(queue,[f'mock://catalog/Brand{i}/shoes/one' for i in range(19)],config=AgentConfig(
            learning_only=True,limits={'image_calls':0},model_budget=policy()).model_dump())
        results=[]
        for index in range(20):
            result=worker.once();assert result is not None;results.append(result)
            if index%5==4:worker.close();worker=Worker(queue.store.root)
        assert results[0]['id']==blocked['runs'][0]['id'] and results[0]['reason']=='model_budget_exceeded'
        assert {r['id'] for r in results[1:]}=={r['id'] for r in others['runs']}
        assert all(r['reason']=='learning_review' for r in results[1:])
        assert all(r['usage'].get('image_calls',0)==0 for r in results)
        for row in results:
            totals=ModelLedger(queue.store).total_tokens(row['id'])
            assert totals['used']+totals['reserved']<=totals['ceiling']
        assert queue.store.db.execute('SELECT COUNT(*) FROM leases').fetchone()[0]==0
        assert worker.once() is None
    finally:worker.close();queue.close()
