import argparse
import logging
import time

from DMR.Uploader.biliwebapi import BiliWebApi
from DMR.Uploader.replay_danmaku import ReplayDanmakuPublisher, public_cids, read_ass, validate_bvid


def main():
    parser = argparse.ArgumentParser(description='发布或重试发布 B 站回放的独立弹幕')
    parser.add_argument('--repo', default='qxpdev/bilibili-replay-danmaku-data', help='GitHub owner/repo')
    commands = parser.add_subparsers(dest='command', required=True)
    publish = commands.add_parser('publish', help='手动绑定并发布已完成的 ASS 文件')
    publish.add_argument('ass')
    publish.add_argument('bvid')
    publish.add_argument('cid', type=int)
    retry = commands.add_parser('retry', help='重试此前已投稿的分段弹幕')
    retry.add_argument('--cookies', required=True, help='原稿件的 B 站上传 Cookie 文件')
    retry.add_argument('--watch', action='store_true', help='持续每分钟重试')
    retry.add_argument('--bvid', help='按远端文件名补绑未保存 BV 的稿件')
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    publisher = ReplayDanmakuPublisher(args.repo)
    if args.command == 'publish':
        if str(args.cid) not in public_cids(args.bvid):
            parser.error('该 BV/CID 当前不属于公开的 B 站回放')
        print(publisher.publish(args.bvid, args.cid, read_ass(args.ass)))
        return 0

    if args.bvid:
        validate_bvid(args.bvid)
    uploader = BiliWebApi(cookies=args.cookies)
    try:
        while True:
            uploader.refresh_cookies()
            remaining = publisher.retry(uploader.cookies_path, uploader.get_remote_data, args.bvid)
            if remaining or not args.watch:
                print(f'仍有 {remaining} 个分段待发布。')
            if not args.watch:
                return 1 if remaining else 0
            time.sleep(60)
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
