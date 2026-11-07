import threading
import unittest
from unittest.mock import patch
from trial_pipeline import TrialPipeline

class CurrentSearchTests(unittest.TestCase):
    def test_current_reply_routes_search_and_preserves_receipts(self):
        p=TrialPipeline({'web_search':{'enabled':True}},action_base_url='http://127.0.0.1:1/v1')
        events=[]
        with patch('web_search.NativeSearchReply') as native:
            native.return_value.generate.return_value=('已核实。',{'used':True,'searched':True,'search_status':'success','sources':[]})
            answer=p._cloud_reply('联网搜索今天的新闻',None,threading.Event(),lambda *e:events.append(e))
            self.assertEqual(answer,'已核实。')
            self.assertTrue(p._last_cloud_metrics['web_search']['searched'])
            kwargs=native.return_value.generate.call_args.kwargs
            self.assertNotIn('persona',kwargs)
            self.assertNotIn('context_summary',kwargs)
            self.assertIn('本地时间',kwargs['local_context'])
    def test_clock_question_uses_program_without_cloud(self):
        p=TrialPipeline({},action_base_url='http://127.0.0.1:1/v1')
        with patch.object(p,'_cloud',side_effect=AssertionError('model guessing time')):
            answer=p._cloud_reply('现在几点',None,threading.Event(),lambda *a:None)
        self.assertIn('现在是',answer)
        self.assertEqual(p._last_cloud_metrics['local_clock']['source'],'system_clock')
    def test_disabled_search_never_falls_through_to_unverified_cloud(self):
        p=TrialPipeline({'web_search':{'enabled':False}},action_base_url='http://127.0.0.1:1/v1')
        with patch.object(p,'_cloud',side_effect=AssertionError('unverified reply')):
            answer=p._cloud_reply('联网搜索今天的新闻',None,threading.Event(),lambda *a:None)
        self.assertIn('关闭',answer)
        self.assertFalse(p._last_cloud_metrics['web_search']['searched'])

if __name__=='__main__':unittest.main()
