"""Short task names may cancel one listed reminder, never ambiguous rows."""
import unittest
import test_r53_conversation_agent as fixtures


class ReminderNameTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ConversationTests()
        self.fixture.setUp()

    def tearDown(self):
        self.fixture.tearDown()

    def create(self, text, key):
        return self.fixture.reminders.execute(
            'create_reminder',
            {'text': text, 'at': self.fixture.at(), 'advance_minutes': 0}, key)['id']

    def test_unique_quoted_short_name_cancels_only_matching_reminder(self):
        first = self.create('完成回归补水甲', 'a')
        second = self.create('检查回归电池乙', 'b')
        self.fixture.run_agent('请取消“回归补水甲”这个提醒。', [
            fixtures.call('list_reminders'), fixtures.call('cancel_reminder', id=first), fixtures.finish('已取消。')])
        pending = {row['id'] for row in self.fixture.reminders.rows()}
        self.assertNotIn(first, pending)
        self.assertIn(second, pending)

    def test_quoted_fragment_matching_multiple_rows_cancels_neither(self):
        first = self.create('完成回归补水甲', 'a')
        second = self.create('完成回归补水乙', 'b')
        self.fixture.run_agent('请取消“回归补水”的提醒。', [
            fixtures.call('list_reminders'), fixtures.call('cancel_reminder', id=first), fixtures.finish('请明确是哪一条。')])
        self.assertEqual({row['id'] for row in self.fixture.reminders.rows()}, {first, second})
        self.assertTrue(any(item.get('error') == 'ambiguous_cancel_target'
                            for item in self.fixture.outcomes()))


if __name__ == '__main__':
    unittest.main()
