# astrbot_plugin_sing

AstrBot 的「点歌翻唱」插件：按歌名点歌，自动下载音频并交给本机 RVC 服务完成人声分离、换声和混音。

命令可以**不加斜杠**，直接说「唱个 年轮 听一下」就能触发。

## 功能

- **点歌翻唱**：说歌名 → 搜索下载 → 分离人声 → RVC 换声 → 混音输出
- **纯人声翻唱**：只要换声后的人声，不要伴奏
- **双音源**：QQ 音乐 + 网易云，可自动回退，也可在命令里指定
- **多触发写法**：`唱一首` / `唱首` / `唱个` / `唱原音`，带不带斜杠都行
- **文案可配**：所有回复语都能在配置页改，支持占位符
- **重复请求去重**：同一条消息被平台重复派发时只处理一次

## 依赖

本插件只负责「点歌 → 调用翻唱服务」，真正的换声要另外跑一个服务：

1. **RVC AI Cover Service**（端口 18888）
   - 仓库：https://github.com/tignioj/RVC-AI-Cover-Service
   - 需要 Windows + NVIDIA 显卡 + 一份 RVC 整合包（自带 `tools/ai_cover_service.py`、PyMSS 权重、ffmpeg）
   - 启动：`runtime\python.exe tools\ai_cover_service.py`

2. **音乐搜索接口**
   - 默认用 `https://jkapi.com/api/music`，需要在配置里填自己的 `apiKey`
   - 接口返回 `music_url` 后由插件下载

## 安装

把整个目录放进 AstrBot 的插件目录：

```
AstrBot/data/plugins/astrbot_plugin_sing
```

然后在面板「插件」页重载，或重启 AstrBot。

## 命令

| 命令 | 说明 |
|---|---|
| `唱一首 歌手-歌名` | 带伴奏翻唱 |
| `唱首 歌手-歌名` | 同上，简写 |
| `唱个 歌手-歌名` | 同上，口语写法 |
| `唱原音 歌手-歌名` | 只发换声后人声（无伴奏） |
| `唱状态` | 查看翻唱服务状态 |
| `唱模型` | 列出可用音色 |

参数（都可选，顺序随意）：

```
唱一首 歌手-歌名 [音色] [人声变调] [平台]
```

- **音色**：翻唱服务 `assets/weights` 里的模型名，省略用配置的默认值
- **人声变调**：-24 ~ 24 半音，默认 0
- **平台**：`qq` / `网易云` / `wy` / `wyy` / `netease` 等，省略则按配置

示例：

```
唱个 年轮 听一下
唱一首 不是花火呀-年轮
唱首 年轮 guanguanV1 0 网易云
唱原音 年轮 2 qq
```

## 配置

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `music_api_url` | `https://jkapi.com/api/music` | 音乐搜索接口 |
| `music_api_key` | 空 | 接口密钥，必填 |
| `music_platform` | `both` | `both`=先 QQ 后网易云；也可固定 `qq`/`wy` |
| `service_url` | `http://127.0.0.1:18888` | 翻唱服务地址 |
| `api_token` | 空 | 服务鉴权令牌 |
| `default_model` | `guanguanV1` | 默认音色 |
| `timeout_seconds` | 1800 | 单次翻唱超时 |
| `dedupe_seconds` | 300 | 重复请求去重窗口 |
| `send_as_record` | true | true=语音消息，false=MP3 文件 |
| `index_rate` / `rms_mix_rate` / `protect` | 0.75 / 0.25 / 0.25 | RVC 推理参数 |

### 文案模板

以下字段都可在配置页修改，支持占位符：

| 字段 | 默认文案 | 占位符 |
|---|---|---|
| `msg_searching` | 正在搜索「{keyword}」… | `{keyword}` |
| `msg_found` | 找到：{artist} - {title}（{album}）｜{platform} | `{artist}` `{title}` `{album}` `{keyword}` `{platform}` |
| `msg_done` | 翻唱完成：{model}｜{title} | `{model}` `{title}` |
| `msg_done_shift` | 翻唱完成：{model}｜{title}｜人声变调 {transpose} | 同上 + `{transpose}` |
| `msg_vocal_done` | 干声版完成：{model}｜{title} | `{model}` `{title}` |
| `msg_vocal_done_shift` | 干声版完成：{model}｜{title}｜人声变调 {transpose} | 同上 + `{transpose}` |
| `msg_usage` | 用法提示 | 无 |
| `msg_no_key` | 插件还没配置音乐接口密钥… | 无 |
| `msg_bad_transpose` | 人声变调必须在 -24 到 24 之间。 | 无 |
| `msg_error_search` | 搜索失败：{error} | `{error}` |
| `msg_error_download` | 下载失败：{error} | `{error}` |
| `msg_error_cover` | 翻唱失败：{error} | `{error}` |
| `msg_timeout` | 翻唱超时（{seconds} 秒）… | `{seconds}` |

占位符写错不会导致发送失败：未识别的占位符会原样保留。

## 工作原理

```
用户：唱个 年轮 听一下
  ↓ 解析出 歌名=年轮、音色=默认、变调=0、平台=自动
  ↓ 调用音乐接口（QQ 音乐 → 网易云）
  ↓ 下载 mp3 到插件数据目录
  ↓ multipart POST {service_url}/cover
  ↓ 服务：PyMSS 去伴奏 → 去混响 → RVC 换声 → FFmpeg 混音
  ↓ 返回 mp3，作为语音消息发送
```

`唱原音` 与 `唱一首` 走同一条链路，区别是调用服务时把 `instrumental_gain` 设为 0，混音阶段静音伴奏。

## 注意事项

- 翻唱服务一次只能处理一个任务，多人同时点会排队；
- 翻唱占 4–6 GB 显存，和 TTS 服务同时跑时 12 GB 显卡会比较紧张；
- 下载的音频和成品会保存在插件数据目录，插件会自动保留最近 12 个文件。

## License

MIT
