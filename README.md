# 微信定时卡点消息工具（cardpoint）

在**微信 PC 版**上实现「定时、卡点发送」消息：充分考虑网络延迟、微信服务器延迟、
微信时间（服务器时间）、对方收到消息的延迟，综合补偿后，让消息在目标时刻
（可精确到毫秒）**抵达对方**。

> 发送方式为 **OCR 定位 + 剪贴板 + SendInput 键盘模拟**，**不使用任何 hook、
> DLL 注入、内存修改**，封号风险远低于注入方案（与人工操作等效）。

---

## 1. 精度能做到多少（先说结论，诚实说明）

| 环节 | 精度 |
|---|---|
| NTP 对时（本机时间 ≈ 微信服务器时间） | ±10~30ms（阿里/腾讯 NTP），局域网 ±1~5ms |
| 「按下回车」这一瞬间的触发精度 | **±0.1~1ms**（QPC 忙等） |
| 本机链路（回车 → 自己窗口气泡） | 实测典型 20~150ms，校准后按实测补偿 |
| 服务器腿 + 对方设备投递 | 典型 60~400ms，只能按**平均值**补偿 |
| **对方最终收到时刻** | 目标时刻 ±（网络抖动）。好网络 ±50~100ms；差网络 ±200ms+ |

要点：
- 「我这一侧什么时候按回车」可以做到**毫秒级**，这是本工具的强项；
- 「对方设备什么时候收到」受网络抖动限制，发送方**无法**消除抖动，只能消除**系统性偏差**
  （即让大量发送的平均到达时刻 = 目标时刻）；
- 对方必须**在线**（微信前台/后台运行且网络正常），离线消息无法保证按时送达；
- 想进一步压到 ±20ms 以内：实测调参（见 4.4 节），且尽量用 `timer` 模式。

两种卡点模式：
- `timer`（推荐，精度最高）：NTP 对时 + 高精度忙等，触发精度 ±1ms；
- `ocr_clock`（OCR 参与卡点）：OCR 轮询屏幕上的数字时钟（本工具自带的穿透浮层或
  任意大号时钟），用最近采样预测目标时刻再进入忙等，触发精度 ±30~80ms。
  适合「想用 OCR 方式卡点」或把外部时钟源接进来的场景。

---

## 2. 原理

### 2.1 消息是怎么发出去的（无 hook）

```
剪贴板写入文本 → Ctrl+V 粘贴到微信输入框 → OCR 校验文本已就位
→ 在 T - lead 处 SendInput 注入回车 → OCR 校验气泡出现
```

- `SendInput` 注入的是系统级键盘事件，与真实按键完全等效，微信无法区分；
- 全程**不读取/修改微信进程内存**、不注入线程、不调用任何未公开接口；
- OCR 只用来「看」屏幕（识别搜索框、发送按钮、气泡、时钟），不触碰微信内部。

### 2.2 延迟模型（卡点的核心）

```
目标时刻 T（对方收到）
   = 回车时刻 + 输入开销 + 本机链路 + 服务器腿 + 投递延迟

回车时刻 = T - lead
lead     = 输入开销 + 本机链路(min) + 服务器/投递余量 + 抖动缓冲
```

| 分量 | 含义 | 怎么获得 |
|---|---|---|
| 输入开销 | 忙等到达 → 回车事件注入完成 | 固定 ~1ms，运行中实测 |
| 本机链路 | 回车 → 自己窗口气泡 | `calibrate` 命令实测（OCR 找标记气泡），取 min |
| 服务器/投递 | 本机 → 服务器 → 对方设备 | 发送方无法直接观测，用 `delivery_margin_ms` 估算，**建议实测调参** |
| 抖动缓冲 | 网络抖动预留，防「平均对、单次早」 | 配置，默认 30ms |

### 2.3 微信时间（服务器时间）

微信聊天时间戳由服务器下发，即标准时间。工具通过 NTP（阿里/腾讯公共服务器）把本机
时间校准到 ±10~30ms，作为「微信时间」的近似。微信 PC 端界面只显示到分钟级时间戳，
无法用作毫秒级对时，所以 NTP 是唯一现实手段。

---

## 3. 安装

需要 Python 3.10+（已在 3.14 验证）。国内网络请用清华镜像（wheel 不走被墙的
`files.pythonhosted.org`）：

```powershell
pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements.txt
```

OCR 后端：
- 默认使用 **Windows 内置 OCR**（winrt），离线、支持中文；
  若识别中文失败，请在 Windows「设置 → 时间和语言 → 语言」中确认安装了
  「中文(简体)」及可选功能「光学字符识别(OCR)」。
- 可选 Tesseract：自行安装 Tesseract-OCR（含 chi_sim 语言包）+ `pip install pytesseract`，
  并在 `config.json` 的 `ocr.tesseract_exe` 填路径。

---

## 4. 使用步骤

### 4.1 首次准备

```powershell
python main.py sync       # 1) NTP 对时自测（应看到 offset 几毫秒~几十毫秒）
python main.py ocrtest    # 2) OCR 自测（应识别出 "23:59:58.742 测试中文消息"）
python main.py selftest   # 3) 非侵入自测（剪贴板/窗口查找/OCR）
```

确认：
- 微信 PC 已登录且主窗口可见；
- 目标聊天（联系人/群）存在于微信；
- OCR 自测通过（这是卡点与校验的基础）。

### 4.2 可视化界面（推荐日常使用）

```powershell
python main.py gui
```

界面功能：
- **延迟状态面板**：NTP 时钟偏移/RTT、本机链路、服务器腿（含实测建议值）、总 lead；
  启动后自动探测网络 RTT，代理环境下会提示"网络不可测"
- **延迟曲线**：最近 N 次 NTP RTT / 网络 RTT 采样折线
- **预设消息**：内置若干预设，可一键填入/添加/删除（存到 config.json）
- **发送设置**：接收者、消息内容、日期 + 时间（HH:MM:SS.mmm）、快捷卡点按钮
  （现在+15秒 / 下一分钟整 / 今天23:59:59.500 / 明天00:00:00）、timer/ocr_clock 模式
- **一键操作**：卡点发送（后台线程，不卡界面）、NTP 对时、校准本机链路、探测网络 RTT
- **运行日志 + 发送报告**：实时滚动显示

### 4.3 网络 RTT 探测（改进服务器腿估算）

```powershell
python main.py probe   # 或 GUI 里点「探测网络 RTT」
```

用公共 DoH 解析微信服务器真实 IP 并直连测 TCP RTT（p50/p95），自动推算：

```
delivery_margin ≈ RTT_p95 / 2（单程网络腿） + 服务器处理(~50ms) + 对方推送(~30ms)
```

- 实测例：p95=92ms → 单程 46ms → 建议 margin ≈ 128ms
- 代理环境（Clash fake-ip / TUN）下会检测并提示"网络不可测"，回退估算值；
  直连网络下可把建议值写入 `timing.delivery_margin_ms`

### 4.4 校准本机链路延迟（推荐首次做一次）

```powershell
python main.py calibrate --count 5
```

会在「文件传输助手」里发 5 条标记消息，实测「回车 → 气泡」延迟，
并打印建议的 `local_link_ms` 值，抄进 `config.json` 的 `timing.local_link_ms`。

### 4.5 正式发送

```powershell
# 定时器模式（推荐，±1ms 触发）
python main.py send --chat 张三 --time "2026-01-01 00:00:00.000" --text "新年快乐！"

# 或者只给时分秒（今天该时刻，已过则明天）
python main.py send --chat 张三 --time "00:00:00" --text "新年快乐！"

# OCR 时钟模式（先用 4.4 配好 clock_region）
python main.py send --chat 张三 --time "00:00:00" --text "新年快乐！" --mode ocr_clock

# 发送前自动校准（适合低频使用）
python main.py send --chat 张三 --time "00:00:00" --text "新年快乐！" --calibrate

# 用 config.json 里的 message 配置
python main.py send --config
```

发送前流程（全部提前完成，不占用热路径）：
1. NTP 对时；2. `Ctrl+F` 搜索 → 逐字输入联系人名 → `Enter` 进入聊天
   （流程与成熟方案 ChatAI-流萤 一致；回车后自动防御检查，误开「搜一搜」
   网页会立即关闭并中止）；3. 提前 5 秒粘贴消息并 OCR 校验（中文前缀
   多候选匹配）；4. 热路径忙等；5. 回车；6. OCR 校验气泡并出报告。

> 微信 4.0 进入聊天后焦点**自动落在输入框**，全程无需点击输入框，
> 也不会点到消息区（不会误开图片）。

### 4.6 实测数据（2026-08-29，微信 4.0 独立聊天窗口，Windows 11）

```
目标时刻:  17:04:34.310   lead=231.0ms
回车按下:  17:04:34.081   相对计划 +1.6ms   ← 触发精度
气泡出现:  本机链路 32.7ms
预计对方收到: 17:04:34.233（= 回车 + 本机链路 + 服务器/投递 120ms）
```

连续多次实测触发精度 **+0.4 ~ +1.7ms**（QPC 忙等 + SendInput），本机链路
32~53ms。建议把实测值写进配置：`timing.local_link_ms`（或运行 `calibrate`
自动测量）。

### 4.7 OCR 时钟模式配置（可选）

```powershell
python main.py clock --preview --time "00:00:00"
```

出现可拖动的黑色数字时钟浮层（穿透鼠标、不挡微信），控制台每 2 秒打印当前位置：
`[x, y, x2, y2]`。把坐标抄进 `config.json`：

```json
"timing": { "clock_region": [100, 100, 820, 320] }
```

浮层显示的是 NTP 校正后的时间，OCR 读它来预测卡点时刻。
也可以把 `clock_region` 指向任意大号数字时钟（如浏览器打开 `scripts/countdown.html`）。

### 4.8 实测调参（把到达误差压到最小）

`delivery_margin_ms`（服务器腿 + 投递）无法从发送方直接测得，建议实测：

1. 发一条测试消息给目标对象，请对方报「收到时刻」；
2. 若对方**早于**目标时刻收到：把 `delivery_margin_ms` **调大** 对应差值；
   若**晚于**：调小；
3. 测 3~5 次取中位数，写入 `config.json`；
4. 也可以用 `timing.lead_override_ms` 直接覆盖总提前量（最直接）。

---

## 5. config.json 说明

```jsonc
{
  "message": {            // send --config 时使用的默认任务
    "text": "新年快乐！",
    "recipient": "文件传输助手",
    "target_time": "00:00:00.000",
    "mode": "timer",      // timer | ocr_clock
    "lead_ms": 0,         // 0=自动
    "auto_calibrate": false
  },
  "timing": {
    "ntp_servers": ["ntp.aliyun.com", "ntp.tencent.com", "cn.pool.ntp.org", "time.windows.com"],
    "local_link_ms": 80,        // calibrate 实测后覆盖
    "delivery_margin_ms": 120,  // 服务器+投递，按 4.5 实测调
    "jitter_buffer_ms": 30,
    "lead_override_ms": 0,      // 直接覆盖总提前量
    "clock_region": [100, 100, 820, 320],
    "clock_font_size": 96
  },
  "ocr": { "backend": "auto", "language": "zh-Hans", "tesseract_exe": "" },
  "log": { "level": "INFO", "file": "cardpoint.log" }
}
```

---

## 6. 注意事项 / 风险提示

- 运行期间请**不要动鼠标键盘**，尤其热路径前的几秒（微信窗口须在前台）；
- 发送对象通过 OCR 搜索结果严格匹配，找不到即中止，不会发错人；
- 消息粘贴后用 OCR 校验，校验不过即中止，不会发空消息；
- 首次使用建议先在「文件传输助手」上试跑；
- 微信界面改版后 OCR 定位可能失效，`wechat_ui.py` 里有固定布局兜底，可调；
- 本工具仅用于个人合法场景（祝福、提醒、业务定时消息），请遵守微信用户协议
  与当地法规，发送频率与内容自担风险。

## 7. 项目结构

```
main.py                    CLI 入口
cardpoint/
  clock.py                 NTP 对时 + QPC 忙等（毫秒级触发）
  ocr.py                   OCR 后端（Windows 内置 OCR / Tesseract）
  window.py                Win32 窗口操作（查找/激活/截图/点击，纯 ctypes）
  inputer.py               剪贴板 + SendInput（无 hook 输入）
  clockwindow.py           点击穿透的置顶数字时钟浮层（OCR 时钟源）
  wechat_ui.py             微信 UI 交互（OCR 定位搜索框/输入框/气泡）
  latency.py               延迟校准 + lead 模型
  scheduler.py             卡点调度器（timer / ocr_clock 双模式）
  config.py                配置加载
scripts/countdown.html     可选浏览器时钟源
```
