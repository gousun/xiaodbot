import json,threading,unittest
from types import SimpleNamespace
from unittest.mock import Mock
from trial_pipeline import TrialPipeline
from action_planner_backend import build_messages


class CloudPlannerTests(unittest.TestCase):
    def pipeline(self,content='{"action":null}',reason='stop'):
        client=Mock()
        client.with_options.return_value=client
        client.chat.completions.create.return_value=SimpleNamespace(choices=[SimpleNamespace(
            finish_reason=reason,message=SimpleNamespace(content=content))])
        self.client=client
        return TrialPipeline({'pipeline':{'action_planner_backend':'cloud'},'llm':{'model':'deepseek-flash'}},
            action_base_url='http://127.0.0.1:8081/v1',cloud_client=client)

    def test_default_is_local(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:8081/v1')
        self.assertEqual(p.action_planner_backend,'local')
        self.assertEqual(p.action_model_name,'xiaod-action')

    def test_unknown_backend_fails_explicitly(self):
        with self.assertRaises(ValueError):
            TrialPipeline({'pipeline':{'action_planner_backend':'typo'}},action_base_url='http://127.0.0.1:8081/v1')

    def test_cloud_null_and_truthful_model_identity(self):
        p=self.pipeline()
        self.assertIsNone(p._local_action('不要动',threading.Event()))
        kwargs=self.client.chat.completions.create.call_args.kwargs
        self.assertEqual(kwargs['model'],'deepseek-flash')
        self.assertEqual(kwargs['response_format'],{'type':'json_object'})
        self.assertEqual(self.client.with_options.call_args.kwargs,{'timeout':10.0,'max_retries':0})

    def test_cancel_before_network(self):
        p=self.pipeline();cancel=threading.Event();cancel.set()
        with self.assertRaises(InterruptedError):p._local_action('点头',cancel)
        self.client.with_options.assert_not_called()

    def test_cancel_after_network_discards_plan(self):
        p=self.pipeline();cancel=threading.Event()
        def response(**kwargs):
            cancel.set()
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',message=SimpleNamespace(content='{"action":null}'))])
        self.client.chat.completions.create.side_effect=response
        with self.assertRaises(InterruptedError):p._local_action('点头',cancel)

    def test_truncated_or_blank_not_accepted(self):
        for content,reason in [('{}','length'),('   ','stop'),('{"action":null,"unexpected":1}','stop')]:
            with self.assertRaises(RuntimeError):self.pipeline(content,reason)._local_action('点头',threading.Event())

    def test_cloud_uses_existing_bounds_parser(self):
        obj={'action':{'duration_ms':1000,'posture':'auto','joints':{'head_lift':[[0,90],[1000,999]]},'tracks':{'linear':[],'turn':[]}}}
        with self.assertRaises(RuntimeError):self.pipeline(json.dumps(obj))._local_action('点头',threading.Event())

    def test_real_history_occurs_after_examples(self):
        p=self.pipeline();p._history=[{'role':'user','content':'刚才说的是左手。'},{'role':'assistant','content':'好。'}]
        messages=build_messages(p,'换另一只手')
        self.assertIn('刚才说的是左手。',messages[-1]['content'])
        self.assertTrue(messages[-1]['content'].endswith('换另一只手'))

    def test_cloud_timeout_uses_existing_fixed_error_category(self):
        import httpx
        from openai import APITimeoutError
        p=self.pipeline()
        self.client.chat.completions.create.side_effect=APITimeoutError(request=httpx.Request('POST','https://example.test'))
        with self.assertRaises(TimeoutError):p._local_action('点头',threading.Event())

    def test_cli_supports_nonpersistent_switch(self):
        from service import parse_args,config_from_args
        cfg=config_from_args(parse_args(['--action-planner-backend','cloud']))
        self.assertEqual(cfg.action_planner_backend,'cloud')
