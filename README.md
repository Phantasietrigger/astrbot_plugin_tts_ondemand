<img src="./logo.png" width="88" height="88" align="right" alt="TTS 按需语音">

# TTS 按需语音（astrbot_plugin_tts_ondemand）

给 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 用的 TTS 智能分流插件：**短句按概率转语音，长文发文字；用户点名要语音时可跳过概率**。默认配合 **MiniMax T2A** 使用，支持按情绪调整语气，并能把正文里的语音标签在发文字时自动清掉。

---

## 功能

[更新日志](CHANGELOG.md) · [多语言锚定设置](#多语言锚定)

- **长短分流**：按“清洗后的文本”判断字数，超过上限直接发文字，不调用 TTS。
- **概率触发**：普通短句按设定概率转语音。
- **按需语音（强制）**：用户用自然语言要求语音时，本轮跳过普通字数上限和概率，仍受按需字数上限约束；合成失败时保留文字。
  - 第一层：本地正则，0 Token、0 延迟；
  - 第二层：正则没命中时，调用 AstrBot 的**判断模型（Decision Provider）**兜底，能听懂“你能开口哄哄我吗”这类委婉说法；
  - 同一轮只判断一次，结果缓存在事件上，不重复消耗。
- **MiniMax 情绪语气**：把回复里的 `（笑）`、`[sad]` 等标记和情绪关键词转成 MiniMax 的 `voice_setting.emotion` 参数；可选让判断模型在 `happy / sad / angry / fearful / disgusted / surprised / calm / neutral` 中挑一个。
- **严格的 disgusted**：只有出现“恶心 / 想吐 / 反胃”等强反感词才允许触发厌恶语气；判断模型给出的 `disgusted` 置信度不足时会降级为 `angry`，避免把傲娇、吐槽读成嫌恶。
- **标签清理**：转语音时保留 `(laughs)`、`(sighs)`、`<#0.5#>` 等标签给 MiniMax 发声；发文字时自动剥离，代码块和行内代码不受影响。
- **情绪提示词开关**：可把一段“语气标签说明”自动追加到系统提示词末尾，不需要手改人设。
- **语音记忆**：记录发过的语音内容，被引用时告诉大模型自己说过什么（可在配置中关闭）。
- **平台跳过**：可把 `webchat` 等平台加入 `skip_platforms`，该平台完全不参与 TTS。

---

## 环境要求

- AstrBot `>= 4.29.4`
- 一个可用的 TTS Provider。默认使用 **MiniMax TTS**（`minimax_tts_api`），也可以为当前会话配置其他 TTS Provider
- 如果要“按需语音”的自然语言兜底：在 AstrBot 里配置任意 **判断模型 / Decision Provider**（可选）

> 建议把 AstrBot 内置 TTS 的触发概率设为 `0`，统一交给本插件控制。

---

## 安装

### 方式一：从 GitHub 安装

在 AstrBot 后台 → 插件 → 安装插件 → 填入仓库地址：

```
https://github.com/Phantasietrigger/astrbot_plugin_tts_ondemand
```

### 方式二：手动安装

把整个目录放到：

```
AstrBot/data/plugins/astrbot_plugin_tts_ondemand/
```

然后重启 AstrBot 或在插件页重载。

---

## 配置说明（后台可视化调整）

| 配置项 | 默认 | 说明 |
|---|---|---|
| `enabled` | `true` | 插件总开关 |
| `respect_session_tts` | `true` | 遵循 AstrBot 会话 TTS 开关。关闭此选项可让插件独立控制 |
| `tts_timeout` | `30` | 情绪直连与普通合成共享的秒数，翻译和判断另计。0 表示插件不限时 |
| `max_chars` | `80` | 普通语音的字数上限，超过发文字；`0` = 不限 |
| `min_chars` | `1` | 太短不转语音 |
| `trigger_probability` | `1.0` | 普通短句转语音的概率 |
| `anchor_language` | 关闭 | 语音语言：关闭、日语或英语 |
| `anchor_provider` | 空 | 翻译用的对话模型，留空跟随当前会话 |
| `on_demand` | `true` | 用户点名要语音时强制转 |
| `on_demand_max_chars` | `200` | 强制语音的字数兜底，防止合成超长音频 |
| `on_demand_use_decision` | `true` | 正则没命中时用判断模型兜底 |
| `on_demand_decision_threshold` | `0.6` | 判断为“要语音”的概率阈值 |
| `on_demand_decision_provider` | 空 | 指定按需语音的判断模型；留空用默认判断模型 |
| `on_demand_soft_cues` | 见默认值 | 出现这些词才值得调用判断模型，省 Token |
| `skip_platforms` | `[]` | 跳过的平台，例如填 `webchat` |
| `minimax_emotion` | `true` | MiniMax 情绪合成开关。开启：插件识别情绪并传给 MiniMax；关闭：交给 TTS 模型自己的情绪配置（如 auto）自动判断 |
| `minimax_emotion_keywords` | 见默认值 | 格式 `情绪\|关键词,关键词` |
| `minimax_emotion_judge` | `false` | 关键词没命中时，用判断模型识别情绪 |
| `minimax_emotion_judge_provider` | 空 | 指定情绪判断模型；留空用默认判断模型 |
| `disgusted_min_probability` | `0.8` | disgusted 的置信度门槛，不够降级为 angry |
| `disgusted_keywords` | 见默认值 | 允许触发厌恶的强反感词 |
| `strip_tags_in_text` | `true` | 发文字时清理语音标签 |
| `emotion_prompt_enable` | `false` | 自动追加“语气标签说明”到系统提示词 |
| `emotion_prompt` | 见默认值 | 追加的提示词内容 |
| `voice_memory` | `true` | 记录语音内容 |
| `keep_text` | `false` | 转语音时是否同时保留文字 |

`trigger_probability` 默认 `1.0`（所有符合条件的普通短句都尝试转语音）；想偶尔听到，可以设为 `0.2`。

其余过滤项（链接、代码块、@、Emoji、Markdown）沿用原有配置，可按需开关。

---

## 多语言锚定

在配置中将「语音语言」从关闭改为日语或英语。字数、去重和概率按翻译前的回复判断，按需语音也使用同一目标语言。只有准备合成时才调用翻译模型一次（默认使用当前会话对话模型，不带历史）。翻译超时、未通过基础文字检查或合成失败时保留原文；同时发文字时也显示原文。语音记忆保存翻译后的台词。请选支持目标语言的音色。此设置不控制其他插件或系统直接发送的音频。

## 工作流程

```
收到回复
  ├─ 会话禁用 TTS 或按需模式识别到明确拒绝语音？ → 保留文字
  ├─ 是否跳过平台？ → 是：只清理文字标签，结束
  ├─ 清洗文本（去链接/代码/Emoji/Markdown）
  ├─ 字数是否符合当前模式的上限？ → 否：发文字（清理标签）
  ├─ 普通回复按概率抽取，按需语音跳过抽取
  ├─ 开启语言锚定时，将原文翻译为指定语言的口语台词
  ├─ 按需用原文判断情绪，关闭情绪合成时沿用提供商设置
  └─ 调用当前 TTS Provider → 成功则发送语音
```

---

## v2.6.1 升级说明

保留原有配置键和已保存的自定义列表。缺失的按需长度上限默认为 200，显式设置的 0 仍表示不限长。启用按需识别后，“别发语音”“打字就行”等明确要求会阻止本插件本轮合成。自定义排除规则仍只排除强制语音。其他插件和 AstrBot 内置语音需分别配置。

同一事件按原文去重，保留不同链接、数字和标点。引用素材和最近语音记录随本轮用户消息传入模型。语音记忆在 AstrBot 发送后钩子触发时记录，平台实际送达情况取决于适配器。过期记录立即停止参与查询，每 10 分钟清理一次，重载时等待写盘完成。

## 本地测试

在插件目录运行 `python -m unittest discover -s tests -v`。默认使用离线模拟组件，无需密钥。已安装 AstrBot 的独立测试环境可以设置环境变量 `REAL_ASTRBOT=1` 以使用框架组件。两种模式均模拟服务商和平台发送。

## MiniMax 情绪说明

`speech-2.8-hd / speech-2.8-turbo` 支持 `happy / sad / angry / fearful / disgusted / surprised / calm` 等情绪；`whisper`、`fluent` 在 2.8 上会自动降级为 `calm`。

正文里也可以直接写 `(laughs)`、`(sighs)`、`(gasps)`、`<#0.5#>` 等标签；转语音时会保留，发文字时会被清理。

---

## 致谢与许可

- 本项目基于 [zhouinzhe/astrbot_plugin_tts_by_length](https://github.com/zhouinzhe/astrbot_plugin_tts_by_length)（MIT）修改而来，保留原作者的版权声明。
- 主要改动：按需语音判断模型兜底、MiniMax 情绪注入、严格 disgusted 判定、发文字标签清理、情绪提示词开关、平台跳过等。
- 采用 **MIT License**，详见 [LICENSE](LICENSE)。
