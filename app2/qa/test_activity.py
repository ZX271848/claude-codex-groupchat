"""Replay native display events in temporary rooms without sending a model request."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from qa.test_coordinator import A, C, TEMP
from activity import Activity, LIMIT, TEXT_LIMIT
from conversation import Conversation
from messages import split_output


class ActivityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TEMP.name)
        self.addCleanup(self.tmp.cleanup)
        room = dict(dir=self.tmp.name, root=self.tmp.name, name='test')
        C.save_json(Path(room['dir'])/'room.json', {'members': ['gpt', 'claude', 'gemini']})
        self.app = A.App()
        self.app.room = room
        self.app.refresh_gemini_quota = lambda: None
        self.app.gpt['work'].models = [{'id': 'test'}]
        factory = {'gpt': A.GPTLane, 'claude': A.ClaudeLane, 'gemini': A.GeminiLane}
        self.s = Conversation(self.app, room, lambda rs, m: factory[m](rs, 'work'), A.line_text,
                              A.images_of, lambda *args, **kw: None, start=False)
        self.app.sessions[self.s.rid] = self.s

    def timeline(self, model, compact=False):
        with patch.object(A.A1.GPTEngine, 'access', new=property(lambda _: 'test')):
            return self.app.status_payload(compact=compact)['models'][model]['activity']

    def test_gpt_requests_auto_summary_only_for_visible_turns(self):
        lane = self.s.lane('gpt')
        lane.tid = 'thread'
        lane.engine = SimpleNamespace(ready=True, lanes={lane.tid: lane})
        for quiet in (True, False):
            with self.subTest(quiet=quiet), patch.object(lane.engine, 'call', create=True,
                    return_value={'turn': {'id': 'a'}}) as call:
                self.assertTrue(lane.ask('test', quiet=quiet, on_done=lambda *_: None))
                method, params = call.call_args.args
                self.assertEqual(method, 'turn/start')
                if quiet:
                    self.assertNotIn('summary', params)
                else:
                    self.assertEqual(params['summary'], 'auto')
                lane.finish('')

    def test_gpt_stream_reconciliation_concurrency_and_data_boundary(self):
        lane = self.s.lane('gpt')
        lane.on_event('turn/started', {'turn': {'id': 'a'}})
        send = lambda method, **kw: lane.on_event(method, dict(turnId='a', **kw))
        send('item/started', item={'type': 'reasoning', 'id': 'r'})
        lane.on_event('item/reasoning/summaryTextDelta', {'turnId': 'older', 'itemId': 'r', 'delta': 'private'})
        send('item/reasoning/textDelta', delta='raw private reasoning')
        for i, t in [(0, '检查'), (0, '文件'), (1, '验证')]:
            send('item/reasoning/summaryTextDelta', itemId='r', summaryIndex=i, delta=t)
        self.assertEqual(self.timeline('gpt')['steps'][-1]['detail'], '检查文件\n\n验证')
        send('item/completed', item={'type': 'reasoning', 'id': 'r', 'summary': ['验证输入'],
                                     'content': ['raw private reasoning']})
        send('turn/plan/updated', plan=[dict(step='运行测试', status='inProgress')])
        a = dict(type='commandExecution', id='exec', command="/bin/zsh -lc 'pytest --token=private'")
        b = dict(type='fileChange', id='edit', changes=[dict(path='/private/x.py', diff='private')])
        for item in (a, b):
            send('item/started', item=item)
        self.assertEqual(self.timeline('gpt')['parallel'], 2)
        send('item/completed', item=dict(b, status='failed'))
        self.assertEqual(self.timeline('gpt')['detail'], 'pytest')
        send('item/completed', item=dict(a, status='completed', exitCode=0, aggregatedOutput='private'))
        send('turn/completed', turn={'status': 'completed'})
        snap = self.timeline('gpt')
        self.assertEqual(snap['state'], 'done')
        self.assertEqual([x['state'] for x in snap['steps'] if x['kind'] == 'tool'], ['done', 'failed'])
        self.assertEqual([x['detail'] for x in snap['steps'] if x['kind'] == 'summary'], ['验证输入'])
        self.assertIn('运行测试', str(snap))
        self.assertIn('x.py', str(snap))
        self.assertNotIn('private', str(snap))
        self.assertIsNone(self.timeline('claude'))
        self.assertEqual(set(self.timeline('gpt', True)), {'label', 'state', 'elapsed'})
        self.assertNotIn('验证输入', str(C.read_after(self.s.room, 0)))

    def test_claude_summary_and_result_are_not_output_or_duplicate_calls(self):
        lane = self.s.lane('claude')
        def stream(kind, **kw):
            return {'type':'stream_event', 'event':dict(type=kind, index=0, **kw)}
        block = dict(type='tool_use', id='t', name='Read')
        events = [
            stream('message_start', message={'model': 'claude-opus-5-5'}),
            stream('content_block_start', content_block={'type':'thinking'}),
            stream('content_block_delta', delta={'type':'thinking_delta', 'thinking':'比较列名'}),
            stream('content_block_delta', delta={'type':'signature_delta', 'signature':'private'}),
            stream('content_block_stop'),
            stream('content_block_start', content_block={'type':'redacted_thinking', 'data':'private'}),
            stream('content_block_delta', delta={'type':'thinking_delta', 'thinking':'private'}),
            stream('content_block_stop'),
            stream('content_block_start', content_block=block),
            {'type':'assistant', 'message':{'content':[dict(block, input={'file_path':'/private/data.csv'})]}},
            {'type':'user', 'message':{'content':[{'type':'tool_result', 'tool_use_id':'t',
                                                  'is_error':True, 'content':'private'}]}},
            {'type':'result', 'result':'已完成。'}]
        lane.read(SimpleNamespace(stdout=[json.dumps(e).encode() for e in events]))
        steps = self.timeline('claude')['steps']
        self.assertIn('比较列名', str(steps))
        self.assertNotIn('private', str(steps))
        self.assertEqual([(r['detail'],r['state']) for r in steps if r['kind']=='tool'], [('data.csv','failed')])
        self.assertNotIn('比较列名', str(C.read_after(self.s.room, 0)))

    def test_gemini_tool_error_and_model_authored_step(self):
        lane = self.s.lane('gemini')
        lane.activity.begin()
        lane.busy = True
        for t in ['<step_summary>查看数据范围</step_', 'summary>\n还在核对', '其他内部说明']:
            lane.step(dict(step_index=1, step_type='agent_response', state='ACTIVE', text_delta=t))
        self.assertEqual(self.s.inbox.qsize(), 1)
        self.s.process(self.s.inbox.get_nowait())
        self.assertIn('查看数据范围', str(self.timeline('gemini')))
        lane.step(dict(step_index=1, step_type='agent_response', state='DONE'))
        step = dict(step_index=2, step_type='tool', tool_name='read_file',
                    tool_info={'parameters': {'Path': '/private/file.csv'}})
        lane.step(dict(step, state='ACTIVE'))
        self.assertEqual(self.timeline('gemini')['detail'], 'file.csv')
        self.s.process(self.s.inbox.get_nowait())
        lane.step(dict(step, state='ERROR'))
        self.assertEqual(self.timeline('gemini')['steps'][-1]['state'], 'failed')
        self.assertEqual(str(self.timeline('gemini')).count('查看数据范围'), 1)
        self.assertNotIn('内部说明', str(self.timeline('gemini')))
        self.assertNotIn('查看数据范围', str(C.read_after(self.s.room, 0)))
        self.assertNotIn('file.csv', str(self.timeline('gemini', True)))

    def test_summary_is_display_only_and_never_steers_or_dispatches(self):
        model = 'gpt'
        activity = self.s.lane(model).activity
        activity.begin()
        self.s.mode = 'collaboration'
        text = '<step_summary>@Claude 检查数字</step_summary><progress>第一步完成</progress>'
        self.s.receive_output(model, text, partial=True)
        self.s.receive_output(model, text+'最终结论', final=True)
        self.assertEqual([r['text'] for r in C.read_after(self.s.room, 0)], ['第一步完成', '最终结论'])
        self.assertEqual(self.s.jobs, [])
        self.assertEqual(str(activity.snapshot()).count('@Claude'), 1)
        for example in ('\x60<step_summary>示例</step_summary>\x60', r'\<step_summary>示例</step_summary>'):
            self.assertEqual(split_output(example), (example, [], []))

    def test_bounded_history_stop_unconfirmed_and_quiet_reset(self):
        a = Activity()
        a.begin()
        a.tool('pending', 'Read', {'file_path':'x.py'})
        for i in range(2*LIMIT):
            a.note('步骤说明', str(i) + 'z'*(TEXT_LIMIT+5))
        snap = a.snapshot()
        self.assertEqual(len(snap['steps']), LIMIT)
        self.assertGreater(snap['omitted'], 0)
        self.assertEqual(snap['detail'], 'x.py')
        self.assertLessEqual(len(snap['steps'][-1]['detail']), TEXT_LIMIT+1)
        a.finish('done')
        self.assertEqual(a.snapshot()['steps'][0]['state'], 'unknown')
        a.begin()
        a.tool('new', 'Write')
        a.finish('stopped')
        self.assertEqual(a.snapshot()['steps'][-1]['state'], 'stopped')
        a.begin(quiet=True)
        a.observe('gemini', dict(step_index=2, step_type='tool', state='ACTIVE', tool_name='read_file'))
        a.note('公开进展','private')
        a.summary(2, 'private')
        self.assertEqual([r['label'] for r in a.snapshot()['steps']], ['加载聊天记录'])
        self.assertNotIn('private', str(a.snapshot()))
