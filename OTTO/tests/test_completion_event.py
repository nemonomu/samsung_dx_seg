import argparse
import json
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from common import completion_event, db_save, pipeline


class Config:
    COUNTRY = 'SEG'
    ACCOUNT_NAME = 'OTTO'
    PRODUCT = 'TV'
    DB_TABLE = 'dx_seg.dx_seg_tv_retail_com'


def arguments(**overrides):
    return argparse.Namespace(**({'only': 'all', 'limit': 0, 'start': 1, 'db_dry_run': False,
                                 'save_html': False, 'pdp_supplement': 'none', 'detail_sleep': 0} | overrides))


def manifests():
    return {'listing': {'success': True, 'status': 'completed', 'crocotile_complete': True},
            'targets': {'final_target_rows': 300, 'main_target_unique': 300, 'bsr_rank_limit': 100,
                        'bsr_ranked_rows': 100, 'bsr_tagged_rows': 100},
            'full': {'product': 'TV', 'batch_id': 'o_20261113_020033', 'output_rows': 300},
            'db': {'success': True, 'dry_run': False, 'batch_ids': ['o_20261113_020033'],
                   'csv_rows': 300, 'inserted': 300, 'inserted_columns': ['batch_id', 'main_rank', 'bsr_rank',
                       'account_name', 'product', 'country', 'item', 'product_url', 'crawl_strdatetime'], 'product': 'TV',
                   'account_name': 'OTTO', 'schema': 'dx_seg', 'table': 'dx_seg_tv_retail_com',
                   'missing_batch_rows': 0, 'scope_mismatch_rows': 0, 'main_ranked_rows': 300,
                   'main_unique_ranks': 300, 'bsr_ranked_rows': 100, 'bsr_unique_ranks': 100,
                   'main_ranks': list(range(1, 301)), 'bsr_ranks': list(range(1, 101))}}


class CompletionEventTests(unittest.TestCase):
    def test_invalid_rank_does_not_break_completion_diagnostics(self):
        self.assertIsNone(db_save._as_int("inf"))

    def test_full_pipeline_records_completion_only_after_confirmed_commit(self):
        evidence = manifests()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'DX_COLLECTION_EVENTS_DIR': tmp}), \
             patch.object(pipeline.schema, 'run'), \
             patch.object(pipeline.listing, 'run', return_value=evidence['listing']), \
             patch.object(pipeline.targets, 'run', return_value=evidence['targets']), \
             patch.object(pipeline.full_output, 'run', return_value=evidence['full']), \
             patch.object(pipeline.delivery_postprocess, 'run'), \
             patch.object(pipeline.db_save, 'run', return_value=evidence['db']), \
             patch.object(pipeline.notify, 'run'):
            self.assertEqual(pipeline.run(Config(), arguments()), 0)
            paths = list(Path(tmp).glob('*.json'))
            self.assertEqual(len(paths), 1)
            event = json.loads(paths[0].read_text(encoding='utf-8'))
        self.assertEqual(event['status'], 'completed')
        self.assertEqual(event['batch_id'], 'o_20261113_020033')
        self.assertEqual(event['counts'], {'MAIN': 300, 'BSR': 100, 'total': 300})
        self.assertIsNone(event['data_date'])
        self.assertEqual(event['run_mode'], 'unknown')
        self.assertTrue(event['finished_at'].endswith('+00:00'))

    def test_dry_run_skipped_partial_or_wrong_batch_never_proves_completion(self):
        for change in ('dry', 'skipped', 'missing_batch', 'different_batch', 'partial', 'missing_columns', 'bsr_outside', 'missing_bsr', 'duplicate_bsr', 'missing_rank_one'):
            with self.subTest(change=change):
                evidence = manifests()
                if change == 'dry':
                    evidence['db']['dry_run'] = True
                elif change == 'skipped':
                    evidence['db']['inserted'] = 0
                elif change == 'missing_batch':
                    evidence['full']['batch_id'] = ''
                elif change == 'different_batch':
                    evidence['db']['batch_ids'] = ['other']
                elif change == 'partial':
                    evidence['targets']['bsr_ranked_rows'] = 99
                elif change == 'bsr_outside':
                    evidence['targets']['bsr_tagged_rows'] = 0
                    evidence['targets']['bsr_outside_main'] = 100
                elif change == 'missing_bsr':
                    evidence['db']['bsr_ranked_rows'] = 0
                elif change == 'duplicate_bsr':
                    evidence['db']['bsr_unique_ranks'] = 99
                elif change == 'missing_rank_one':
                    evidence['db']['main_ranks'] = list(range(2, 302))
                else:
                    evidence['db']['inserted_columns'] = None
                self.assertIsNone(completion_event.completed_batch(Config(), evidence))

    def test_only_full_runs_emit_and_failures_are_not_complete(self):
        for args in (arguments(only='db'), arguments(limit=1), arguments(start=2), arguments(db_dry_run=True)):
            self.assertFalse(completion_event.full_run(args))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'DX_COLLECTION_EVENTS_DIR': tmp}), \
             patch.object(pipeline, '_run', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                pipeline.run(Config(), arguments())
            event, = [json.loads(p.read_text(encoding='utf-8')) for p in Path(tmp).glob('*.json')]
        self.assertEqual(event['status'], 'failed')
        self.assertIsNone(event['batch_id'])

    def test_bad_or_missing_evidence_records_unverified_not_completed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'DX_COLLECTION_EVENTS_DIR': tmp}), \
             patch.object(pipeline, '_run', return_value=(0, {})):
            self.assertEqual(pipeline.run(Config(), arguments()), 0)
            event, = [json.loads(p.read_text(encoding='utf-8')) for p in Path(tmp).glob('*.json')]
        self.assertEqual(event['status'], 'unverified')
        self.assertIsNone(event['batch_id'])

    def test_committed_event_is_written_before_notification_and_survives_its_failure(self):
        evidence = manifests()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'DX_COLLECTION_EVENTS_DIR': tmp}), \
             patch.object(pipeline.schema, 'run'), \
             patch.object(pipeline.listing, 'run', return_value=evidence['listing']), \
             patch.object(pipeline.targets, 'run', return_value=evidence['targets']), \
             patch.object(pipeline.full_output, 'run', return_value=evidence['full']), \
             patch.object(pipeline.delivery_postprocess, 'run'), \
             patch.object(pipeline.db_save, 'run', return_value=evidence['db']), \
             patch.object(pipeline.notify, 'run', side_effect=RuntimeError('notify failed')):
            with self.assertRaisesRegex(RuntimeError, 'notify failed'):
                pipeline.run(Config(), arguments())
            event, = [json.loads(p.read_text(encoding='utf-8')) for p in Path(tmp).glob('*.json')]
        self.assertEqual(event['status'], 'completed')
        self.assertEqual(event['finished_at'], event['db_commit_observed_at'])

    def test_db_exception_does_not_claim_commit_failed(self):
        evidence = manifests()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {'DX_COLLECTION_EVENTS_DIR': tmp}), \
             patch.object(pipeline.schema, 'run'), \
             patch.object(pipeline.listing, 'run', return_value=evidence['listing']), \
             patch.object(pipeline.targets, 'run', return_value=evidence['targets']), \
             patch.object(pipeline.full_output, 'run', return_value=evidence['full']), \
             patch.object(pipeline.delivery_postprocess, 'run'), \
             patch.object(pipeline.db_save, 'run', side_effect=RuntimeError('commit outcome unknown')), \
             patch.object(pipeline.notify, 'run'):
            self.assertEqual(pipeline.run(Config(), arguments()), 1)
            event, = [json.loads(p.read_text(encoding='utf-8')) for p in Path(tmp).glob('*.json')]
        self.assertEqual(event['status'], 'unverified')
        self.assertIsNone(event['db_commit_observed_at'])

    def test_event_write_failure_emits_health_marker_without_retrying_db(self):
        evidence = manifests()
        output = io.StringIO()
        with patch.object(pipeline.schema, 'run'), \
             patch.object(pipeline.listing, 'run', return_value=evidence['listing']), \
             patch.object(pipeline.targets, 'run', return_value=evidence['targets']), \
             patch.object(pipeline.full_output, 'run', return_value=evidence['full']), \
             patch.object(pipeline.delivery_postprocess, 'run'), \
             patch.object(pipeline.db_save, 'run', return_value=evidence['db']) as save, \
             patch.object(pipeline.notify, 'run'), \
             patch.object(pipeline.completion_event, 'record', side_effect=OSError('disk full')), \
             patch('sys.stdout', output):
            self.assertEqual(pipeline.run(Config(), arguments()), 0)
        save.assert_called_once()
        self.assertIn('DX_COMPLETION_EVENT_WRITE_FAILED product=TV status=completed error=OSError', output.getvalue())


if __name__ == '__main__':
    unittest.main()
