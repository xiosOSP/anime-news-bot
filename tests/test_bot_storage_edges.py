"""Regression tests for bounded post feedback and durable news deferral."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

import post_feedback as pf
from news_deferral import NewsDeferralStore
from post_text import fit_to_limit


class StorageEdges(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'data.json'

    @patch.object(pf, 'POSTS_MAX', 1)
    def test_digest_tracks_only_retained_posts(self):
        log = pf.ChannelPostLog(self.path)
        for i in range(2):
            log.record_post(i, 'Премьера')
            log.record_edit(i, 'Трейлер')
        posts, edits = pf.ChannelPostLog(self.path).window()
        self.assertEqual((len(posts), len(edits)), (1, 1))
        self.assertIn('(100%)', pf.weekly_digest(posts, edits))

    def test_skip_noop_but_save_revert(self):
        writer = Mock()
        log = pf.ChannelPostLog(self.path, writer=writer)
        log.record_post(1, 'Пост')
        log.record_edit(1, 'Пост')
        self.assertEqual(writer.call_count, 1)
        log.record_edit(1, 'Другой')
        log.record_edit(1, 'Пост')
        self.assertEqual(writer.call_count, 3)
        self.assertEqual(log.window()[1], [])

    def test_bad_rows_do_not_break_digest(self):
        data = {'posts': {'1': {'at': 'bad'}, '2': {'at': 50, 'text': 'OK'}},
                'edits': {'2': {'at': 51, 'pairs': [['x']]}}}
        self.path.write_text(json.dumps(data), encoding='utf-8')
        log = pf.ChannelPostLog(self.path)
        self.assertEqual(log.window(now=60), ([data['posts']['2']], []))

    def test_metadata_cannot_replace_original(self):
        log = pf.ChannelPostLog(self.path)
        log.record_post(1, 'Новость', {'at': 1, 'text': 'Подмена'})
        self.assertEqual(log.window()[0][0]['text'], 'Новость')

    def test_huge_timestamp_disables_wait(self):
        row = {'first_at': 10**400, 'attempts': 1}
        self.path.write_text(json.dumps({'items': {'k': row}}), encoding='utf-8')
        self.assertTrue(NewsDeferralStore(self.path).storage_error)

    def test_failed_wait_does_not_consume_attempt(self):
        store = NewsDeferralStore(self.path)
        with patch.object(store, '_save', side_effect=OSError):
            self.assertEqual(store.reserve('a', 0, 3, 60), (False, 0))
        self.assertTrue(store.storage_error)
        self.assertFalse(store._items)

    def test_caption_without_space(self):
        for limit in (-1, 0, 1, 4):
            self.assertLessEqual(len(fit_to_limit('Анонс', limit)), max(0, limit))
