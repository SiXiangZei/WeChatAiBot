# 微信自动回复

在 Windows 上监听微信的独立聊天窗口，用大模型生成回复，再发回对应的窗口。

- **群聊**：有人艾特了你设置的名字，并且后面有内容，才会回复。
- **一对一**：对方发来文字就会回复。
- **图片、视频、文件**：不支持，会直接回复「不支持图片，视频，文件」。

每条回复前面会加上 `【自动回复】`。

默认只在每天 09:00–18:00 回复。

## 前置依赖

- Windows 10 或 Windows 11，64 位。
- 微信电脑版 4.x，已登录。要回复的会话需要打开成独立窗口。窗口可以最小化。
- 64 位 Python 3.9 或更高。
- Python 包：`pywin32`、`comtypes`、`uiautomation`、`numpy`。
- 一个大模型的 API 密钥。我们用的是 Cursor，也可以换成其他大模型。

## 安装

```bat
pip install pywin32 comtypes uiautomation numpy
```



## 配置

打开 `config.ini` 修改。保存后就会生效，不用重新启动。

```ini
[sessions]
; 群聊窗口的名字
group =
; 一对一窗口的名字，填对方的名字
private =

[mention]
; 群聊里被艾特的名字，不用写 @
at_name =

[schedule]
interval_seconds = 10
work_start = 09:00
work_end = 18:00

[reply]
prefix = 【自动回复】

[cursor]
api_base = https://api.cursor.com
api_key =
model =
```

独立窗口的标题要和这里填的名字完全一致。一对一填对方的名字。多个名字用英文逗号隔开。

`api_key` 不要发给别人，也不要传到 GitHub。

## 启动

1. 打开微信，把要回复的会话打开成独立窗口。
2. 在 `config.ini` 填好窗口名字和 API 密钥。
3. 双击 `启动监听.bat`。关掉这个窗口就会停止。

## 生成回复用的模型

回复内容由大模型生成。我们用的是 Cursor，配置在 `[cursor]` 里。这只是我们的选择，不要求你也用 Cursor，可以换成其他大模型。

换大模型时，接口方式可能不一样，只改配置里的地址和密钥不一定能接上。生成回复的代码在 `wechat_bot.py` 的 `cursor_reply`，换模型时改这一段。

## 参考工程

[wechatauto-replica](https://github.com/fanyuantaier/wechatauto-replica)

## 免责声明

本项目仅供个人学习、研究使用，禁止用于商业用途。

使用本项目即表示你同意：

- 自行承担使用过程中的全部风险，包括账号异常、消息误发、漏发或回复内容不准确。
- 遵守微信及相关平台的使用规定，不要用它骚扰他人、群发营销或做其他违规的事。
- 大模型生成的回复不保证正确，发出前如有需要请自行核对。
- API 密钥由你自己保管。因密钥泄露造成的损失，与本项目无关。
