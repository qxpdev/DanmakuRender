import base64
from functools import partial
import hashlib
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import time

import requests


logger = logging.getLogger(__name__)
OUTBOX = Path('.state/replay-danmaku')
TOKEN_ENV = 'DMR_DANMAKU_GITHUB_TOKEN'
_TIMESTAMP = re.compile(r'(\d+):([0-5]\d):([0-5]\d|60)\.(\d{2})')
_ASS_TAG = re.compile(r'\{\\[^{}]*\}')
_COLOR = re.compile(r'\\1c(?:&H)?([0-9a-f]{6})&', re.IGNORECASE)


def read_ass(path):
    """Read the R2L events produced by DanmakuRender, using the recorded timeline."""
    events = []
    with open(path, encoding='utf-8-sig') as source:
        for line in source:
            if not line.startswith('Dialogue:'):
                continue
            fields = line.rstrip('\r\n').split(',', 9)
            if len(fields) != 10:
                raise ValueError('ASS 中存在无法解析的 Dialogue 行')
            if fields[3].strip() != 'R2L':
                continue
            timestamp = _TIMESTAMP.fullmatch(fields[1].strip())
            if not timestamp or (timestamp[3] == '60' and timestamp[4] != '00'):
                raise ValueError('ASS 中存在无效的弹幕时间')
            hours, minutes, seconds, centiseconds = map(int, timestamp.groups())
            text = _ASS_TAG.sub('', fields[9]).replace(r'\N', ' ').replace(r'\n', ' ').strip()
            if not text:
                continue
            event = {
                'time_ms': ((hours * 60 + minutes) * 60 + seconds) * 1000 + centiseconds * 10,
                'text': text,
            }
            color = _COLOR.search(fields[9])
            if color:
                blue, green, red = bytes.fromhex(color[1])
                event['color'] = f'#{red:02X}{green:02X}{blue:02X}'
            events.append(event)
    return {'events': sorted(events, key=lambda event: event['time_ms'])}


def validate_bvid(bvid):
    if not re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid):
        raise ValueError('BV 号格式不正确')


def public_cids(bvid):
    validate_bvid(bvid)
    response = requests.get(
        'https://api.bilibili.com/x/web-interface/view',
        params={'bvid': bvid},
        headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.bilibili.com/'},
        timeout=10,
    )
    response.raise_for_status()
    video = response.json()
    if video['code'] != 0 or video['data']['bvid'] != bvid:
        return set()
    return {str(page['cid']) for page in video['data']['pages']}


class ReplayDanmakuPublisher:
    def __init__(self, repo, outbox=OUTBOX):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+', repo) or repo.split('/')[1] in ('.', '..'):
            raise ValueError('弹幕仓库必须使用 GitHub 的 owner/repo 格式')
        self.repo = repo
        self.outbox = Path(outbox)

    def stage(self, cookies_path, filename, bvid, document):
        if bvid:
            validate_bvid(bvid)
        record = {
            'repo': self.repo,
            'cookies_path': str(Path(cookies_path).resolve()),
            'bvid': bvid,
            'filename': filename,
            'document': document,
        }
        identity = json.dumps([self.repo, record['cookies_path'], filename]).encode('utf-8')
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / (hashlib.sha256(identity).hexdigest() + '.json')
        self._write(path, record)
        return partial(self._bind, path, record)

    @staticmethod
    def _write(path, record):
        pending = NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False)
        temp_path = Path(pending.name)
        try:
            with pending:
                pending.write(json.dumps(record, ensure_ascii=False).encode('utf-8'))
            temp_path.replace(path)
        finally:
            temp_path.unlink(missing_ok=True)

    def _bind(self, path, record, bvid):
        validate_bvid(bvid)
        self._write(path, {**record, 'bvid': bvid})

    def retry(self, cookies_path, lookup_archive, unbound_bvid=None):
        cookies_path = str(Path(cookies_path).resolve())
        archives = {}
        publicly_visible = {}
        remaining = 0
        for path in sorted(self.outbox.glob('*.json')):
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                if record['repo'] != self.repo or record['cookies_path'] != cookies_path:
                    continue
                bvid = record['bvid'] or unbound_bvid
                if not bvid:
                    remaining += 1
                    continue
                if bvid not in archives:
                    archives[bvid] = lookup_archive(bvid, retries=1)
                archive = archives[bvid]
                if not archive or archive.is_only_self or archive.charging_pay or (archive.dtime or 0) > time.time():
                    remaining += 1
                    continue
                cid = next((str(part['cid']) for part in archive.videos if part['filename'] == record['filename']), None)
                if not cid:
                    remaining += 1
                    continue
                if bvid not in publicly_visible:
                    publicly_visible[bvid] = public_cids(bvid)
                if cid not in publicly_visible[bvid]:
                    remaining += 1
                    continue
                if not record['bvid']:
                    self._bind(path, record, bvid)
                self.publish(bvid, cid, record['document'])
                path.unlink(missing_ok=True)
            except (OSError, UnicodeError, ValueError, KeyError, requests.RequestException) as error:
                logger.warning('回放弹幕发布暂缓，待发布文件 %s：%s', path.name, error)
                remaining += 1
        return remaining

    def publish(self, bvid, cid, document):
        validate_bvid(bvid)
        if not re.fullmatch(r'[1-9]\d*', str(cid)):
            raise ValueError('CID 必须是正整数')
        token = os.environ.get(TOKEN_ENV)
        if not token:
            raise ValueError(f'请设置 {TOKEN_ENV} 环境变量')

        path = f'danmaku/{bvid}/{cid}.json'
        url = f'https://api.github.com/repos/{self.repo}/contents/{path}'
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github.object+json',
            'X-GitHub-Api-Version': '2022-11-28',
        }
        content = json.dumps(document, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        blob = f'blob {len(content)}\0'.encode() + content
        blob_sha = hashlib.sha1(blob).hexdigest()
        existing = requests.get(url, headers=headers, timeout=15)
        update = {
            'message': f'Publish replay danmaku for {bvid} CID {cid}',
            'content': base64.b64encode(content).decode('ascii'),
        }
        if existing.status_code != 404:
            existing.raise_for_status()
            remote_sha = existing.json()['sha']
            if remote_sha == blob_sha:
                return path
            update['sha'] = remote_sha
        response = requests.put(url, headers=headers, json=update, timeout=30)
        response.raise_for_status()
        logger.info('回放弹幕已发布：%s/%s', self.repo, path)
        return path
