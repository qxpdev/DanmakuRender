import base64
import hashlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import requests

from DMR.Uploader.biliwebapi import BiliWebApi, Data
from DMR.Uploader.replay_danmaku import ReplayDanmakuPublisher, read_ass


class ReplayDanmakuTests(unittest.TestCase):
    repo = 'owner/replay-danmaku-data'
    bvid = 'BV1AbcDeFg12'

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.publisher = ReplayDanmakuPublisher(self.repo, self.folder / 'outbox')
        self.ass = self.folder / 'recording.ass'
        self.ass.write_text(
            '[Events]\n'
            'Dialogue: 0,00:00:03.10,00:00:08.10,R2L,,0,0,0,,'
            r'{\move(1920,80,-100,80)}{\alpha&H00\1c123456&}Later, message'
            '\n'
            'Dialogue: 0,00:00:01.20,00:00:06.20,R2L,,0,0,0,,First\n'
            'Dialogue: 0,00:00:00.20,00:00:06.20,message_box,,0,0,0,,Omitted\n',
            encoding='utf-8',
        )

    def test_upload_stages_each_part_then_retries_by_remote_filename(self):
        uploader = BiliWebApi.__new__(BiliWebApi)
        uploader.cookies_path = self.folder / 'account.json'
        uploader.refresh_cookies = Mock()
        uploader.videos = None
        uploader.videoinfo_to_videos = Mock(return_value=Data())
        uploader.get_remote_data = Mock(return_value=None)
        uploader._auto_os = {'os': 'upos', 'query': 'test'}
        uploader._session = Mock()
        uploader._session.get.return_value.json.return_value = {'chunk_size': 10}
        uploader.upos_stream = AsyncMock(side_effect=[
            {'title': 'Same title', 'filename': 'uploaded-first'},
            {'title': 'Same title', 'filename': 'uploaded-last'},
        ])
        uploader.submit = Mock(return_value={'data': {'bvid': self.bvid}})
        files = []
        for stem in ('first', 'last'):
            video = self.folder / f'{stem}.flv'
            video.write_bytes(b'sample')
            ass = self.folder / f'{stem}.ass'
            ass.write_text(
                f'Dialogue: 0,00:00:01.20,00:00:06.20,R2L,,0,0,0,,{stem}\n',
                encoding='utf-8',
            )
            files.append(SimpleNamespace(path=str(video), dm_file_id=str(ass)))
        with patch('DMR.Uploader.biliwebapi.ReplayDanmakuPublisher', return_value=self.publisher):
            self.assertEqual(uploader.upload(files, replay_danmaku_repo=self.repo), (True, self.bvid))
        self.assertEqual(uploader.submit.call_count, 2)
        self.assertEqual(len(list(self.publisher.outbox.glob('*.json'))), 2)

        uploader.get_remote_data.return_value = SimpleNamespace(
            is_only_self=0, charging_pay=0, dtime=0,
            videos=[{'filename': 'uploaded-last', 'cid': 202}, {'filename': 'uploaded-first', 'cid': 101}],
        )
        with (patch('DMR.Uploader.replay_danmaku.public_cids', return_value={'101', '202'}),
              patch.object(self.publisher, 'publish', side_effect=requests.ConnectionError('offline'))):
            self.assertEqual(self.publisher.retry(uploader.cookies_path, uploader.get_remote_data), 2)
        self.assertEqual(len(list(self.publisher.outbox.glob('*.json'))), 2)
        with (patch('DMR.Uploader.replay_danmaku.public_cids', return_value={'101', '202'}),
              patch.object(self.publisher, 'publish') as publish):
            self.assertEqual(self.publisher.retry(uploader.cookies_path, uploader.get_remote_data), 0)
            self.assertCountEqual(
                [(call.args[1], call.args[2]['events'][0]['text']) for call in publish.call_args_list],
                [('101', 'first'), ('202', 'last')],
            )
            self.assertEqual(self.publisher.retry(uploader.cookies_path, uploader.get_remote_data), 0)
            self.assertEqual(publish.call_count, 2)
        self.assertEqual(uploader.submit.call_count, 2)

    def test_private_or_scheduled_archive_stays_pending(self):
        account = self.folder / 'account.json'
        self.publisher.stage(account, 'uploaded', self.bvid, {'events': []})
        archive = SimpleNamespace(
            is_only_self=1, charging_pay=0, dtime=0, videos=[{'filename': 'uploaded', 'cid': 123}],
        )
        with patch.object(self.publisher, 'publish') as publish:
            self.assertEqual(self.publisher.retry(account, Mock(return_value=archive)), 1)
            archive.is_only_self = 0
            archive.dtime = 9_999_999_999
            self.assertEqual(self.publisher.retry(account, Mock(return_value=archive)), 1)
            publish.assert_not_called()

    def test_unbound_record_waits_until_exact_part_is_public(self):
        account = self.folder / 'account.json'
        self.publisher.stage(account, 'uploaded', None, {'events': []})
        archive = Mock(return_value=SimpleNamespace(
            is_only_self=0, charging_pay=0, dtime=0, videos=[{'filename': 'uploaded', 'cid': 321}],
        ))
        with (patch('DMR.Uploader.replay_danmaku.public_cids', return_value=set()) as public,
              patch.object(self.publisher, 'publish') as publish):
            self.assertEqual(self.publisher.retry(account, archive), 1)
            archive.assert_not_called()
            self.assertEqual(self.publisher.retry(account, archive, self.bvid), 1)
            publish.assert_not_called()
            public.return_value = {'321'}
            self.assertEqual(self.publisher.retry(account, archive, self.bvid), 0)
            publish.assert_called_once_with(self.bvid, '321', {'events': []})

    def test_recorder_rounding_to_sixty_seconds_is_normalized(self):
        self.ass.write_text('Dialogue: 0,00:00:60.00,00:01:15.99,R2L,,0,0,0,,Boundary\n', encoding='utf-8')
        self.assertEqual(read_ass(self.ass), {'events': [{'time_ms': 60000, 'text': 'Boundary'}]})

    def test_publish_writes_only_player_data_and_skips_identical_bytes(self):
        document = read_ass(self.ass)
        self.assertEqual(document, {'events': [
            {'time_ms': 1200, 'text': 'First'},
            {'time_ms': 3100, 'text': 'Later, message', 'color': '#563412'},
        ]})
        with (
            patch.dict(os.environ, {'DMR_DANMAKU_GITHUB_TOKEN': 'test-token'}),
            patch('DMR.Uploader.replay_danmaku.requests.get') as get,
            patch('DMR.Uploader.replay_danmaku.requests.put') as put,
        ):
            get.return_value.status_code = 404
            path = self.publisher.publish(self.bvid, 123, document)
            self.assertEqual(path, f'danmaku/{self.bvid}/123.json')
            self.assertEqual(put.call_args.args[0], f'https://api.github.com/repos/{self.repo}/contents/{path}')
            body = base64.b64decode(put.call_args.kwargs['json']['content'])
            self.assertEqual(json.loads(body), document)
            get.return_value.status_code = 200
            get.return_value.json.return_value = {
                'sha': hashlib.sha1(f'blob {len(body)}\0'.encode() + body).hexdigest(),
            }
            self.publisher.publish(self.bvid, 123, document)
            self.assertEqual(put.call_count, 1)


if __name__ == '__main__':
    unittest.main()
