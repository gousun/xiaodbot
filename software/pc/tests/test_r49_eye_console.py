import unittest
from app_runtime import AppRuntime


class EyeConsoleTests(unittest.TestCase):
    def test_unwoken_console_turn_has_valid_emotion_scope(self):
        from test_r34_chat_context_exit import pipeline
        from types import SimpleNamespace
        p=pipeline();epoch=[None];checks=[]
        p.bind_session_epoch_provider(lambda:epoch[0])
        def select(token,text,**kw):
            checks.append(kw['is_current']())
            epoch[0]=3
            checks.append(kw['is_current']())
        p._emotion_selector=SimpleNamespace(select=select)
        p.process('合成表情测试')
        self.assertEqual(checks,[True,False])

    def test_parallel_selection_survives_default_result(self):
        class Pipeline:
            def process(self,text,**kwargs):
                kwargs['emit']('eyes.selected',{'name':'happy','confidence':.9})
                kwargs['emit']('eyes.selection',{'name':'happy','status':'selected','reason':'cloud_selected'})
                return {'reply_text':'合成回复','metrics':{'eye_expression':'neutral'},'package':{}}
        runtime=AppRuntime(Pipeline())
        try:
            tid=runtime.submit('合成输入')
            row=runtime.wait_turn(tid,timeout=3)
            self.assertEqual(row['result']['metrics']['eye_expression'],'happy')
            self.assertEqual(row['result']['metrics']['eye_selection']['name'],'happy')
        finally:runtime.close(timeout=2)
