# 斗鱼录制与 B 站回放弹幕使用说明

[产品需求](douyu-replay-danmaku-prd.md) · [桌面网页插件](https://github.com/qxpdev/bilibili-replay-danmaku) · [公开弹幕数据](https://github.com/qxpdev/bilibili-replay-danmaku-data)

## 录制与登录

使用 FFmpeg 和现有的 DanmakuRender Python 环境。该录制引擎针对 H.264 的 FLV，默认沿用旧修复版的 AAC 音频补偿。安装可选的 Cookie 同步工具依赖，再启动浏览器。请在打开的斗鱼网页上完成正常登录。

```powershell
python -m pip install playwright
python -m playwright install chromium
python -m tools.sync_douyu_cookies
```

保持同步工具运行。默认每 30 秒检查专用 Chromium 配置，Cookie 变动时更新 `.login_info/douyu_watch_cookies.json`。录制器在下次取流时读取新文件。斗鱼要求重登时，在该窗口重新完成登录。可以用 `--output` 指定输出路径，并在任务配置指向同一路径。Docker 部署可挂载整个 `.login_info` 目录，使容器看到文件替换。

在个人配置目录创建 `DMR-<名称>.yml`，将房间地址和 B 站账号名称换成自己的值。B 站登录文件沿用项目现有上传配置。保留任务的 ASS 原件，便于重试及核对时间。启用公开弹幕发布的任务只允许普通文字弹幕和仅含正文的模板。

```yaml
common_event_args:
  auto_render: false
  auto_transcode: false
  auto_upload: true
  auto_clean: false
download_args:
  url: https://www.douyu.com/你的房间号
  engine: ffmpeg_seamless
  output_format: flv
  video: true
  danmaku: true
  sync: false
  dm_format: ass
  dm_filter:
    dm_type: danmaku
  dm_template:
    danmaku: '{CONTENT}'
    ass_text: null
  stream_option:
    douyu_watch_cookies: .login_info/douyu_watch_cookies.json
upload_args:
  src_video:
    target: bilibili
    engine: biliwebapi
    account: 你的B站上传账号名称
    replay_danmaku_repo: qxpdev/bilibili-replay-danmaku-data
```

用 `python main.py --config 路径` 启动录制器。每个完成的原视频分段按原有流程投稿。自动绑定使用上传时取得的远端分 P 文件名，与 B 站创作中心返回的 CID 匹配，然后核对该 CID 已可在公开稿件中查看。

## 独立发布

在录制机上配置仅能向数据仓库写入 **Contents** 的 GitHub 令牌，传给弹幕发布进程的环境变量 `DMR_DANMAKU_GITHUB_TOKEN`。例如在 PowerShell 中输入令牌并启动发布进程。

```powershell
$env:DMR_DANMAKU_GITHUB_TOKEN = Read-Host -MaskInput 'GitHub 数据仓库令牌'
python -m tools.publish_replay_danmaku retry --cookies '你的B站登录文件.json' --watch
```

发布进程每分钟扫描 `.state/replay-danmaku`。GitHub 暂不可用或 B 站分 P 尚未公开时，记录保留在此目录。重跑发布进程只补发弹幕。部署时请持久化该目录。去掉 `--watch` 可单次重试。如果首个分段已投稿但本地记录尚未保存稿件号，可以加 `--bvid` 并提供实际 BV 号，工具会核对远端分 P 文件名后补绑。

使用 `biliuprs` 时，或试验单条已公开回放时，可以手动发布一份已完成的 ASS。发布前先检查历史 ASS 的文字，确保文件只含允许公开的内容。把下例的 BV 号和 CID 换成该稿件的实际值。

```powershell
python -m tools.publish_replay_danmaku publish '完成的分段.ass' '稿件BV号' 分P的CID
```

数据仓库通过 GitHub Pages 提供 `danmaku/<BV>/<CID>.json`。提交后等 Pages 部署完成，页面插件才可读取新文件。观众按[插件安装说明](https://github.com/qxpdev/bilibili-replay-danmaku#安装与使用)安装，再在播放器打开 **回放弹幕**。
