import io,json,threading,time,unittest
from unittest.mock import Mock
from local_assistant_extensions import LocalAssistant


class LocalExtensionsTests(unittest.TestCase):
    def assistant(self,value,finish='stop'):
        raw=json.dumps({'choices':[{'finish_reason':finish,'message':{'content':json.dumps(value)}}],'usage':{'completion_tokens':12}}).encode()
        self.opener=Mock(side_effect=lambda *a,**k:io.BytesIO(raw))
        return LocalAssistant(opener=self.opener)

    def test_remote_endpoint_rejected(self):
        for endpoint in ('https://api.example.com/v1','http://evil.example/v1'):
            with self.assertRaises(ValueError):LocalAssistant(endpoint)

    def test_no_auth_header_or_cloud_client_for_offline(self):
        assistant=self.assistant({'reply':'96','end_session':False})
        self.assertEqual(assistant.infer('offline',{'current_user':'12乘8'} )['reply'],'96')
        request=self.opener.call_args.args[0]
        self.assertTrue(request.full_url.startswith('http://127.0.0.1:8081/'))
        self.assertIsNone(request.get_header('Authorization'))

    def test_cancel_before_request(self):
        assistant=self.assistant({});cancel=threading.Event();cancel.set()
        with self.assertRaises(InterruptedError):assistant.infer('offline',{},cancel=cancel)
        self.opener.assert_not_called()

    def test_truncation_not_silently_accepted(self):
        assistant=self.assistant({},'length')
        with self.assertRaises(ValueError):assistant.infer('offline',{})

    def test_memory_requires_current_verbatim_evidence(self):
        value={'facts':[{'text':'我喜欢咖啡','evidence':'我喜欢咖啡','kind':'preference','persist':True,'replaces':''}],'expired_ids':[]}
        assistant=self.assistant(value)
        with self.assertRaises(ValueError):assistant.infer('memory',{'current_user':'你好'})

    def test_memory_replacement_id_must_exist(self):
        value={'facts':[{'text':'我喜欢茶','evidence':'我喜欢茶','kind':'preference','persist':True,'replaces':'invented'}],'expired_ids':[]}
        assistant=self.assistant(value)
        with self.assertRaises(ValueError):assistant.infer('memory',{'current_user':'我喜欢茶','known_facts':[]})

    def test_memory_proposal_has_no_database_write(self):
        value={'facts':[{'text':'我喜欢茶','evidence':'我喜欢茶','kind':'preference','persist':True,'replaces':''}],'expired_ids':[]}
        assistant=self.assistant(value)
        with unittest.mock.patch('sqlite3.connect',side_effect=AssertionError('database_write_forbidden')):
            self.assertEqual(assistant.infer('memory',{'current_user':'我喜欢茶'}),value)

    def test_emotion_reuses_real_physical_bounds(self):
        value={'expression':'happy','action':{'duration_ms':1000,'posture':'auto','joints':{'head_lift':[[0,90],[1000,999]]},'tracks':{'linear':[],'turn':[]}}}
        assistant=self.assistant(value)
        with self.assertRaises((ValueError,RuntimeError)):assistant.infer('emotion',{'current_user':'点头'})

    def test_unknown_task_has_no_network_effect(self):
        assistant=self.assistant({})
        with self.assertRaises(ValueError):assistant.infer('run_shell',{})
        self.opener.assert_not_called()

    def test_local_offline_success_claim_without_receipt_is_blocked(self):
        assistant=self.assistant({'reply':'已记住你喜欢茶。','end_session':False})
        with self.assertRaises(ValueError):assistant.infer('offline',{'current_user':'记住我喜欢茶。'})

    def test_absolute_volume_success_claim_without_receipt_is_blocked(self):
        from conversation_agent import _finish_error
        for reply in ('已为您将音量设置为30%。','好的，已为您将音量从 50% 调低 10 个百分点至 40%。','好的，已将音量从50%降低10个百分点至40%。','音量已经降低到40%。'):
            self.assertEqual(_finish_error(reply,False,'音量设置为30%',[],None),'volume_success_receipt_required')
        self.assertIsNone(_finish_error('已读取音量50%，尚未调整。',False,'查询音量',[],None))
        self.assertIsNone(_finish_error('已为您将音量设置为30%。',False,'音量设置为30%',[{'volume_applied':True}],None))

    def test_tool_result_keeps_actual_tool_name(self):
        assistant=self.assistant({})
        assistant.infer=Mock(return_value={'name':'finish','arguments':{'reply':'好。','end_session':False}})
        messages=[{'role':'user','content':'音量小一点。'},
                  {'role':'assistant','tool_calls':[{'id':'a','function':{'name':'get_volume'}}]},
                  {'role':'tool','tool_call_id':'a','content':'{"ok":true,"percent":50}'}]
        assistant.tool_completion(messages,tools=[],cancel_event=threading.Event(),deadline=time.monotonic()+5)
        self.assertEqual(assistant.infer.call_args.args[1]['tool_results'][0]['tool'],'get_volume')

    def test_context_uses_existing_planner_without_cloud(self):
        assistant=self.assistant({'action':None})
        self.assertEqual(assistant.infer('context',{'current_user':'别动','history':[]}),{'action':None})

    def test_emotion_job_keeps_expression_even_without_motion(self):
        from trial_pipeline import TrialPipeline
        from unittest.mock import patch
        p=TrialPipeline({'pipeline':{'local_coordinated_emotion':True}},action_base_url='http://127.0.0.1:8081/v1')
        with patch('local_assistant_extensions.LocalAssistant.infer',return_value={'expression':'happy','action':None}):
            job=p._start_action_job('开心但不要动',threading.Event())
            self.assertTrue(job['done'].wait(2))
            self.assertIsNone(job['error'])
            self.assertIsNone(job['result'])
            self.assertEqual(job['local_expression'],'happy')

    def test_cloud_action_cannot_be_mislabelled_local_coordinator(self):
        from trial_pipeline import TrialPipeline
        with self.assertRaises(ValueError):
            TrialPipeline({'pipeline':{'local_coordinated_emotion':True,'action_planner_backend':'cloud'}},action_base_url='http://127.0.0.1:8081/v1')

    def test_emotion_opt_in_cli(self):
        from service import parse_args,config_from_args
        cfg=config_from_args(parse_args(['--local-coordinated-emotion']))
        self.assertTrue(cfg.local_coordinated_emotion)
