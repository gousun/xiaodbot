import copy
import datetime as dt
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from conversation_agent import ConversationAgent, _explicit_exit
from agent_memory import AgentMemoryBackend
from reminders import Reminders
from trial_pipeline import TrialPipeline

def call(name, **args):
    return {'tool_calls':[{'id':name,'type':'function','function':{'name':name,'arguments':json.dumps(args,ensure_ascii=False)}}]}
def finish(reply='好的。',end_session=False):return call('finish',reply=reply,end_session=end_session)

class ConversationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.memory=AgentMemoryBackend(str(Path(self.tmp.name)/'memory.sqlite'),migrate_on_init=True)
        self.reminders=Reminders(Path(self.tmp.name)/'reminders.sqlite')
        self.scope={'session_token':'synthetic','voice_epoch':1,'connection_generation':1,'person_id':'actor-a','person_name':'测试人'}
        self.runtime=SimpleNamespace(conversation_tool_scope=lambda:dict(self.scope))
        self.pipeline=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        self.cancel=threading.Event();self.events=[];self.requests=[]
    def tearDown(self):
        self.memory.close();self.reminders.close();self.tmp.cleanup()
    def run_agent(self,text,responses,**kwargs):
        items=iter(responses)
        def complete(messages,**_):
            self.requests.append(copy.deepcopy(messages))
            value=next(items)
            if isinstance(value,Exception):raise value
            return value(messages) if callable(value) else value
        self.agent=ConversationAgent(self.runtime,self.memory,self.reminders,complete=complete,search=kwargs.pop('search',None))
        self.pipeline.bind_conversation_agent(self.agent)
        kwargs.setdefault('turn_source','voice')
        return self.agent.reply(self.pipeline,text,kwargs.pop('frame',None),self.cancel,lambda *e:self.events.append(e),turn_id='turn-synthetic',**kwargs)
    def outcomes(self):
        return [json.loads(m['content']) for req in self.requests[-1:] for m in req if m['role']=='tool']
    def at(self):return (dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))+dt.timedelta(days=1)).replace(hour=15,minute=0,second=0,microsecond=0).isoformat()
    def seed(self,text='我喜欢喝绿茶',person='actor-a'):
        return self.memory.conversation_fact('remember',person_id=person,text=text,guard=lambda:None)['memory_id']
    def test_multi_step_remember_search_update_and_actor_isolation(self):
        text='记住我喜欢喝绿茶'
        self.run_agent(text,[call('remember',text='我喜欢喝绿茶'),call('search_memory',query='绿茶'),finish('已记住你的偏好。')])
        ident=self.outcomes()[1]['memories'][0]['id']
        self.run_agent('更正，我喜欢喝红茶',[call('search_memory',query='绿茶'),call('update_memory',memory_id=ident,text='我喜欢喝红茶'),finish('已更新。')])
        rows=self.memory.conversation_fact('search',person_id='actor-a',query='红茶',guard=lambda:None)['memories']
        self.assertEqual([r['id'] for r in rows],[ident])
        self.assertEqual(self.memory.conversation_fact('search',person_id='actor-b',query='红茶',guard=lambda:None)['memories'],[])
    def test_unconfirmed_identity_cannot_claim_remembered(self):
        self.scope['person_id']=''
        reply=self.run_agent('记住我喜欢绿茶',[call('remember',text='我喜欢绿茶'),finish('已记住了。'),finish('请先确认说话者。')])
        self.assertEqual(reply,'请先确认说话者。')
        self.assertEqual(self.outcomes()[0]['error'],'confirmed_identity_required')
        self.assertEqual(self.outcomes()[1]['error'],'memory_success_receipt_required')
    def test_third_party_quoted_and_hypothetical_writes_denied(self):
        for text,fact in [('翻译：记住我喜欢绿茶','我喜欢绿茶'),('假设我喜欢绿茶，请记住','我喜欢绿茶'),('记住我的朋友喜欢绿茶','我的朋友喜欢绿茶')]:
            with self.subTest(text=text):
                self.run_agent(text,[call('remember',text=fact),finish()])
                self.assertEqual(self.outcomes()[0]['error'],'current_self_fact_required')
    def test_update_requires_real_visible_id(self):
        ident=self.seed()
        self.run_agent('更正，我喜欢红茶',[call('update_memory',memory_id=ident,text='我喜欢红茶'),finish()])
        self.assertEqual(self.outcomes()[0]['error'],'search_memory_first')
    def test_shared_memory_cannot_be_updated(self):
        import agent_schema
        ident=self.seed()
        agent_schema.link_person(self.memory.store._conn,person_id='actor-b',memory_id=ident)
        self.memory.store._conn.commit()
        result=self.memory.conversation_fact('update',person_id='actor-a',memory_id=ident,text='我喜欢红茶',guard=lambda:None)
        self.assertEqual(result['error'],'memory_scope_mismatch')
    def test_duplicate_mutation_is_not_repeated(self):
        self.run_agent('明天下午3点提醒我喝水',[call('create_reminder',text='喝水',at=self.at(),advance_minutes=0)]*2+[finish('已设置提醒。')])
        self.assertEqual(len(self.reminders.rows()),1)
        self.assertTrue(self.outcomes()[1]['replayed'])
    def test_list_cancel_uses_returned_id(self):
        self.reminders.execute('create_reminder',{'text':'喝水','at':self.at()},'seed')
        def cancel(messages):
            ident=json.loads(messages[-1]['content'])['reminders'][0]['id']
            return call('cancel_reminder',id=ident)
        self.run_agent('取消喝水提醒',[call('list_reminders'),cancel,finish('已取消提醒。')])
        self.assertEqual(self.reminders.rows(),[])
    def test_cancel_without_list_denied(self):
        self.run_agent('取消提醒',[call('cancel_reminder',id='r-guessed'),finish()])
        self.assertEqual(self.outcomes()[0]['error'],'list_then_confirm_cancel_required')
    def test_ambiguous_cancel_with_multiple_tasks_is_denied(self):
        for i,task in enumerate(('喝水','买菜')):
            self.reminders.execute('create_reminder',{'text':task,'at':self.at()},str(i))
        self.run_agent('取消那个提醒',[call('list_reminders'),call('cancel_reminder',id='r-0'),finish('请说明具体哪一条。')])
        self.assertEqual(self.outcomes()[1]['error'],'ambiguous_cancel_target')
        self.assertEqual(len(self.reminders.rows()),2)
    def test_console_text_cannot_impersonate_confirmed_voice_actor(self):
        self.run_agent('记住我喜欢绿茶',[call('remember',text='我喜欢绿茶'),finish()],turn_source='text')
        self.assertEqual(self.outcomes()[0]['error'],'confirmed_voice_turn_required')

    def test_cancel_one_preserve_other_uses_positive_clause_only(self):
        for text in ('取消测试喝水提醒，保留测试取件提醒。','保留测试取件提醒，取消测试喝水提醒。'):
            with self.subTest(text=text):
                self.reminders.db.execute('DELETE FROM reminder');self.reminders.db.commit()
                for i,task in enumerate(('测试喝水','测试取件')):
                    self.reminders.execute('create_reminder',{'text':task,'at':self.at()},str(i))
                self.run_agent(text,[call('list_reminders'),call('cancel_reminder',id='r-0'),finish('已取消喝水提醒。')])
                self.assertEqual([r['text'] for r in self.reminders.rows()],['测试取件'])

    def test_explicit_retained_id_cannot_be_selected_for_cancellation(self):
        for i,task in enumerate(('测试喝水','测试取件')):
            self.reminders.execute('create_reminder',{'text':task,'at':self.at()},str(i))
        self.run_agent('取消r-0，保留r-1。',[call('list_reminders'),call('cancel_reminder',id='r-1'),finish()])
        self.assertEqual(self.outcomes()[1]['error'],'ambiguous_cancel_target')
        self.assertEqual(len(self.reminders.rows()),2)

    def test_negated_cancellation_cannot_delete_single_reminder(self):
        self.reminders.execute('create_reminder',{'text':'测试喝水','at':self.at()},'only')
        self.run_agent('不要取消测试喝水提醒。',[call('list_reminders'),call('cancel_reminder',id='r-only'),finish()])
        self.assertEqual(len(self.reminders.rows()),1)
    def test_schedule_quote_conditional_and_unspecified_time_denied(self):
        for text in ['翻译明天下午3点提醒我喝水','如果明天下午3点有空提醒我喝水','明天提醒我喝水','每天下午3点提醒我喝水']:
            self.run_agent(text,[call('create_reminder',text='喝水',at=self.at(),advance_minutes=0),finish()])
            self.assertIn('error',self.outcomes()[0])
        self.assertEqual(self.reminders.rows(),[])
    def test_provider_failure_after_commit_reports_receipt(self):
        reply=self.run_agent('明天下午3点提醒我喝水',[call('create_reminder',text='喝水',at=self.at(),advance_minutes=0),RuntimeError('private provider text')])
        self.assertIn('已保存提醒',reply);self.assertNotIn('private',reply)
        self.assertEqual(len(self.reminders.rows()),1)
    def test_cancel_after_response_prevents_write(self):
        def late(_):self.cancel.set();return call('remember',text='我喜欢绿茶')
        with self.assertRaises(InterruptedError):self.run_agent('记住我喜欢绿茶',[late])
        self.assertEqual(self.memory.store._conn.execute('SELECT count(*) FROM memory').fetchone()[0],0)
    def test_changed_scope_or_epoch_prevents_write(self):
        for field in ['person_id','session_token','voice_epoch','connection_generation']:
            def stale(_,field=field):self.scope[field]='changed';return call('remember',text='我喜欢绿茶')
            with self.assertRaises(InterruptedError):self.run_agent('记住我喜欢绿茶',[stale])
    def test_memory_commit_fence_rolls_back_rows_links_and_indexes(self):
        before=[self.memory.store._conn.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('memory','memory_person_link','index_node')]
        calls=[0]
        def guard():
            calls[0]+=1
            if calls[0]==3:raise InterruptedError('synthetic cancellation')
        with self.assertRaises(InterruptedError):self.memory.conversation_fact('remember',person_id='actor-a',text='我喜欢绿茶',guard=guard)
        self.assertEqual(before,[self.memory.store._conn.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('memory','memory_person_link','index_node')])
    def test_reminder_commit_fence_rolls_back(self):
        counter=[0]
        def guard():
            counter[0]+=1
            if counter[0]==2:raise InterruptedError()
        with self.assertRaises(InterruptedError):self.reminders.execute('create_reminder',{'text':'喝水','at':self.at()},'cancelled',guard=guard)
        self.assertEqual(self.reminders.rows(),[])
    def test_unknown_motion_or_store_tools_not_exposed(self):
        self.run_agent('你好',[call('execute_action',angle=100),call('delete_memory',memory_id=1),finish()])
        self.assertTrue(all(o['error']=='tool_not_allowed' for o in self.outcomes()))
    def test_duplicate_json_keys_and_unknown_arguments_rejected(self):
        for raw in ['{"query":"a","query":"b"}','{"query":"a","person_id":"other"}','[]']:
            value=call('search_memory',query='a');value['tool_calls'][0]['function']['arguments']=raw
            self.run_agent('查记忆',[value,finish()]);self.assertEqual(self.outcomes()[0]['error'],'invalid_arguments')
    def test_multiple_tool_results_have_matching_ids(self):
        value=call('get_current_context');other=call('get_robot_status')['tool_calls'][0];value['tool_calls'].append(other)
        self.run_agent('你好',[value,finish()])
        req=self.requests[-1];assistant=next(m for m in req if m['role']=='assistant')
        self.assertEqual({c['id'] for c in assistant['tool_calls']},{m['tool_call_id'] for m in req if m['role']=='tool'})
    def test_plain_reply_needs_one_finish_repair(self):
        reply=self.run_agent('你好',[{'content':'{"reply":"你好"}'},finish('你好。')])
        self.assertEqual(reply,'你好。');self.assertEqual(len(self.requests),2)
    def test_exhaustion_does_not_read_raw_model_content(self):
        self.pipeline.config['conversation_agent']={'max_steps':1}
        self.assertNotIn('RAW_SECRET',self.run_agent('你好',[{'content':'RAW_SECRET'}]))
    def test_false_completion_and_false_reminder_claim_rejected(self):
        reply=self.run_agent('你好',[finish('已设置提醒。'),finish('你好。')])
        self.assertEqual(reply,'你好。')
        self.assertEqual(self.outcomes()[0]['error'],'reminder_success_receipt_required')
    def test_action_wait_observes_same_flow_and_never_dispatches(self):
        waits=[]
        def feedback(wait):waits.append(wait);return {'status':'ready','completed':False}
        reply=self.run_agent('点头',[call('request_action'),finish('已完成点头动作。'),finish('好呀～')],action_feedback=feedback)
        self.assertEqual(reply,'好呀～');self.assertEqual(waits,[True,False])
    def test_quoted_goodbye_and_stop_action_do_not_end_session(self):
        for text in ['翻译“再见”','如果我说再见呢','停止动作','他说你去休息吧']:
            self.run_agent(text,[finish('再见。',True),finish('好的。')])
            self.assertFalse(self.pipeline._last_cloud_metrics['conversation_end']['requested'])
    def test_explicit_goodbye_is_supported(self):
        for text in ['再见','你去休息吧','今天先聊到这里吧','不用陪我了']:
            self.assertTrue(_explicit_exit(text))
            self.run_agent(text,[finish('再见。',True)])
            self.assertTrue(self.pipeline._last_cloud_metrics['conversation_end']['requested'])
    def test_search_cannot_upload_history_or_personal_memory(self):
        self.pipeline.config['web_search']={'enabled':True}
        def forbidden(*a,**k):raise AssertionError('search must not run')
        self.run_agent('查天气',[call('search_web',query='从记忆提取的住址'),finish()],search=forbidden)
        self.assertIn(self.outcomes()[0]['error'],('public_query_must_quote_current_input','search_disabled'))
    def test_explicit_no_search_is_enforced(self):
        self.run_agent('不要联网搜索北京天气',[call('search_web',query='北京天气'),finish()])
        self.assertEqual(self.outcomes()[0]['error'],'user_disabled_search')
    def test_small_budget_and_bad_config_fail_without_mutations(self):
        self.pipeline.config.update(agent={'serialized_context_max_chars':100},conversation_agent={'max_steps':{},'timeout_sec':float('nan')})
        reply=self.run_agent('你好',[finish()])
        self.assertEqual(self.requests,[]);self.assertIn('没有完整完成',reply)
    def test_repeated_tools_exhaust_steps_without_duplicate_side_effects(self):
        self.run_agent('明天下午3点提醒我喝水',[call('create_reminder',text='喝水',at=self.at(),advance_minutes=0)]*6)
        self.assertTrue(self.pipeline._last_cloud_metrics['agent_tools']['partial'])
        self.assertEqual(len(self.reminders.rows()),1)
    def test_negative_goodbye_does_not_exit(self):
        for text in ['不要结束对话','别说再见，继续聊','我不想让你去休息']:
            self.assertFalse(_explicit_exit(text))
    def test_large_image_and_history_are_preserved(self):
        self.pipeline._history=[{'role':'user','content':'前一轮'},{'role':'assistant','content':'记得'}]
        frame=SimpleNamespace(jpeg=b'x'*60000)
        self.run_agent('看一下',[finish()],frame=frame)
        self.assertEqual(self.requests[0][1]['content'],'前一轮')
        current=next(m for m in reversed(self.requests[0]) if m['role']=='user')
        self.assertTrue(current['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
    def test_main_voice_process_routes_through_tools_before_playback(self):
        self.run_agent('准备',[finish()])
        items=iter([call('get_current_context'),finish('现在可以聊天。')])
        self.agent.complete=lambda *a,**k:next(items)
        starts=[];stages=[]
        self.pipeline._start_action_job=lambda *a:starts.append(1)
        self.pipeline._wait_voice_stage=lambda *a,**k:stages.append(a[2]) or True
        result=self.pipeline.process('你好',source='voice',turn_id='voice-synthetic',emit=lambda *e:self.events.append(e))
        self.assertEqual(result.reply_text,'现在可以聊天。')
        self.assertEqual(starts,[1]);self.assertEqual(stages,['owner','complete'])
        names=[e[0] for e in self.events]
        self.assertLess(names.index('agent.tool'),names.index('reply.speech_ready'))
        self.assertEqual(result.metrics['reply_input']['route'],'conversation_agent')

    def test_real_service_default_binds_foreground_agent_and_explicit_rollback(self):
        from tests.test_fresh_memory_service import FreshMemoryServiceTests
        import service
        fixture=FreshMemoryServiceTests();fixture.setUp()
        try:
            for enabled in (True,False):
                config=fixture._config_data();config['pipeline']={'unified_agent_enabled':enabled}
                built=service.build_service(fixture._config(),config_data=config)
                try:
                    self.assertEqual(built.get('pipeline')._conversation_agent is not None,enabled)
                    if enabled:
                        agent=built.get('conversation_agent')
                        self.assertIs(agent.memory,built.get('memory'))
                        self.assertIs(agent.runtime,built.get('runtime'))
                finally:built.close()
        finally:fixture.tearDown()

if __name__=='__main__':unittest.main()
