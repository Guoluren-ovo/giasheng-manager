# 伽声管家 · 伽声耳机管理助手

面向「伽声」USB 头戴耳机的本地网页版管理工具（Python + Flask，纯本地、无外网依赖、无管理员权限要求）。
安装位置：`D:\伽声耳机管理\`　监听地址：`http://127.0.0.1:5002/`（避开 5000 端口的 musicdl-web-player）

---

## 一、它是什么、能做什么 / 不能做什么

这副耳机通过 USB 复合设备（`VID_4C4A / PID_4155`）同时暴露三个身份：
1. **U 盘**（MI_00，盘符 `F:`，FAT32，根目录 48 首 mp3/flac/aac）；
2. **USB 声卡**（MI_01，系统音频端点「扬声器 (USBAudio1.0)」）；
3. **HID 消费者控制设备**（MI_04，只上报机身上的媒体按键）。

厂商没有公开私有协议，电脑无法遥控机内播放/切歌/模式/EQ/固件。因此：

| 能做（已实现并实测） | 不能做（如实说明） |
| --- | --- |
| 曲库扫描、元数据解析、兼容性标记、标签/评分/收藏/备注 | 遥控机内 MP3 播放、切歌、切换模式、EQ、固件升级 |
| 读取并重排 **真实播放顺序**（FAT 根目录条目顺序），改前自动备份、改后回读校验、可一键回滚 | 通过私有命令直接修改机内播放列表数据库（本机没有这种协议） |
| 导入电脑音频并转码为 MP3 / FLAC 16bit 写入耳机（ffmpeg） | 蓝牙相关功能（当前未配对，仅在音频输出页按系统端点呈现） |
| 切换 Windows 默认音频输出（耳机 USB 声卡 ↔ 扬声器）、调节各端点音量/静音 | 控制耳机硬件音量按键（那些键由 Windows 原生响应） |
| 监听耳机 HID 媒体键并映射为动作（试听控制、系统音量等） | —— |
| 曲库整库备份 / 恢复；顺序备份与回滚历史 | —— |
| 曲库页单首 / 批量删除耳机歌曲（二次确认后永久删除、不进回收站、不自动备份；传输中禁删；删除留日志） | —— |
| 安全弹出耳机 U 盘 | —— |
| 在线音乐：多源搜索（默认咪咕）、在线试听、我喜欢、最近播放、搜索历史、下载到本机 / 直存耳机（下载位置可切换本机 / 耳机 U 盘）、一键存到耳机 | —— |

---

## 二、启动方式

- 桌面快捷方式 **伽声管家**（`C:\Users\庞健鹏\Desktop\伽声管家.lnk`）双击即可；
- 或直接双击 `D:\伽声耳机管理\run.bat`（会启动服务并自动打开浏览器）；
- 服务已在运行时再次双击只会重新打开浏览器页面，不会起第二个进程；
- 关闭启动窗口（标题「伽声管家」）即停止服务。

> 运行环境：本机 Python 3.10.9（`C:\Users\庞健鹏\AppData\Local\Programs\Python\Python310\python.exe`），依赖见 `requirements.txt`（已安装：flask、mutagen、pillow、imageio-ffmpeg、psutil、comtypes、pycaw、hidapi、pytest；在线音乐解析 `musicdl==2.14.2`，导入方式 `from musicdl import musicdl`）。

---

## 三、页面说明

左侧 8 个页面 + 底部常驻试听条：

1. **总览**：设备连接状态（耳机名、VID:PID、盘符、FAT32 原始访问状态与条目数、USB 音频、按键接口）、存储用量、曲库统计（总曲数 / 兼容 ok·warn·bad / 总时长）、当前默认输出设备；快捷操作：重新扫描曲库、安全弹出（带确认）。
   - **扫描设备 / 重新连接设备**（顶栏、设备卡、侧栏底部设备状态处均可点）：点击后按钮显示「正在扫描…」并禁用；后端清缓存，在 3 秒内每 ~0.5 秒重试探测一次（插入后自动识别，在线时约 0.6 秒返回），完整探测 USB 设备（VID_4C4A/PID_4155）、USBSTOR 磁盘→盘符、FAT32/卷信息、USB 声卡、HID 按键接口，并重置/重启 HID 按键监听线程等待重连；成功后刷新曲库/顺序/音频/按键状态并提示设备信息与盘符；未找到或部分能力受限时弹窗给出中文说明与排查步骤（检查数据线、换 USB 口、保持开机重插、无需装驱动等），设备卡同步显示「按键接口」状态与上次扫描时间/用时/探测次数。
2. **曲库**：搜索、筛选（全部/兼容/需注意/不兼容/收藏）、排序；每首显示格式、时长、大小、码率/采样率/声道/位深、兼容性徽章（悬停看提示）、收藏星标、试听；点击行打开右侧详情抽屉：完整元数据、1–5 星评分、收藏开关、标签增删、备注（保存即写 `data/library_meta.json`，不改动 U 盘原文件）。行内勾选框可多选，批量条支持全选 / 「删除所选（n）」；行末红色「删除」按钮单首删除，二次确认后永久删除（不进回收站、不自动备份），传输队列进行中按钮置灰禁删；删除记录写 `data/library_delete_log.json`。
3. **播放顺序**：显示 **FAT32 根目录真实条目顺序**（`mode=fat32_raw`，与 Windows 资源管理器按名称排序不同）；拖拽手柄或 ↑/↓ 调整；保存草稿、预览差异（LCS 最小移动数 + 校验）、应用重排（二次确认 → 写盘 → 回读校验）、回滚最近一次、重排历史（每条可回滚到此）。若原始访问不可用会降级为按名扫描并在顶部黄条提示。
4. **导入与转码**：拖拽/多选上传音频 → 选择目标格式（MP3 128/192/320kbps、FLAC 16bit、仅复制原文件）→ 转码写入 `F:\` 根目录（重名自动加 ` (2)`，写后用 mutagen 回读校验）；也支持从本机路径批量导入。
5. **音频输出**：列出活动播放端点，识别「扬声器 (USBAudio1.0)」为伽声耳机；一键设为系统默认输出（Console/Multimedia/Communications 三场景）、调节端点音量（0–100%）、静音切换。
6. **按键映射**：显示 HID 监听状态与设备；开启/停止监听；六个键位（播放/暂停、下一曲、上一曲、音量+、音量-、静音）→ 动作（试听 播放/暂停、试听 下一首、试听 上一首、系统音量 ±5%、系统静音切换、仅记录）下拉即改即存 `data/keymap.json`；最近事件实时列表；「模拟按键」按钮（无物理按键时自测）。
   - 默认映射为「仅记录（不执行动作）」：因为 Windows 本身会响应耳机媒体键，避免一次按键双重触发；想用按键控制网页试听，把对应键映射为「试听 播放/暂停」等即可（若发现与系统响应叠加，可在前端改回）。
7. **备份**：新建曲库备份（把 `F:\` 全部音频完整复制到 `backups\library_<时间>\` 并写 manifest）、列出曲库备份与顺序备份、恢复曲库备份（可按文件名恢复、带确认）。
8. **在线音乐**：多源搜索（默认仅咪咕，可启用其余音源）、在线试听、我喜欢、最近播放、搜索历史、下载到本机、一键存到耳机（可选智能 / FLAC 16bit / MP3 320k 策略，重名跳过 / 改名 / 覆盖，容量不足拦截）；「下载」按钮的保存位置可在本机 / 耳机 U 盘间切换（设置持久化，耳机模式下直存耳机、不写本机 downloads），「存到耳机」按钮始终直存耳机；底部播放条统一播放耳机曲库曲目与在线歌曲。操作步骤与规则详见 `docs\在线音乐使用说明.md`。

底部**试听播放器**：试听走 `/api/library/stream?name=...`（支持 HTTP Range 拖动进度），声音从当前系统默认输出端点播出；想从耳机 USB 声卡出声，请到「音频输出」页把默认设备切到「扬声器 (USBAudio1.0)」。

---

## 四、关键技术机制

### 1. 真实播放顺序（FAT32 根目录原始顺序）
- 直接以 `\\.\F:` 原始卷句柄按 512 字节扇区对齐读取引导扇区（BPB：bps=512、每簇 64 扇区=32768 字节、保留 32 扇区、root_cluster=2、根目录偏移 4194304），沿 FAT 链读完整根目录（本盘根目录 1 个簇 32768 字节，含 181 个槽位），解析 LFN 长名（UTF-16LE + 8.3 校验和）与 8.3 短名项，得到与机内播放一致的条目顺序。非管理员也可用（Medium integrity 下 raw 读/写在成功获取卷锁后均可用）。
- 本机实测的原始顺序前 5 首：`冬眠·2023 - 阿YueYue&刘兆宇.flac`、`离开我的依赖 - 王艳薇.mp3`、`关山酒 - 草帽酱.mp3`、`辞·九门回忆 - 冰幽&解忧草.mp3`、`牵丝戏.mp3`。

### 2. 重排写盘：备份 → 加锁 → 写 → 回读校验 → 可回滚
1. 校验目标顺序与当前文件集合完全一致（缺/多/重复都会拒绝并给中文原因）；
2. 备份：把根目录簇链原始字节存 `backups\rootdir_<时间>.bin`，并写同名 `.json` 清单（before/after 顺序、簇链、偏移、sha256）；
3. `FSCTL_LOCK_VOLUME` 锁卷后按 512 对齐只写内容变化的扇区，`FlushFileBuffers`，随后 `FSCTL_UNLOCK_VOLUME`（不 `FSCTL_LOCK_VOLUME` 直接写会被 Windows 拒绝，错误 5/87）；
4. 回读校验：重新 raw 解析顺序 == 目标、文件集合齐全、所有 LFN 校验和有效、槽位字节整组搬移未被破坏、Windows 侧 `os.listdir` 仍能列全 48 个文件；任一项失败自动用 `.bin` 写回并回读确认；
5. 记录 `data/order_history.json`；每份备份都可回滚（`/api/order/rollback`，同样回读校验）。
- 已知细节：目录表里存在已删除（0xE5）空洞槽位时，重排会把空洞保留在条目区末尾，总槽位数/长度保持不变（否则会写短导致 WriteFile 报 87）。

### 3. 兼容性标记规则（面向机内解码器，保守估计）
- MP3 44.1k/48k 立体声 → 兼容；码率 >320k 或异常采样率 → 需注意；
- FLAC 16bit 且 ≤48kHz 且 ≤2 声道 → 兼容；24bit / >48kHz / 多声道 → 需注意（建议转 FLAC 16bit）；
- AAC（.aac / MP4 容器）→ 需注意（兼容性因固件而异，建议优先 MP3 或 FLAC 16bit）；
- 文件名过长（>80 字符）或含特殊符号 → 需注意。
- 本机 48 首实测：兼容 47、需注意 1（`冬眠-司南.aac`）、不兼容 0；全部解析成功（0 失败）。19 首 FLAC 均为 16bit（24bit 原始件在 `D:\伽声耳机24bit原文件备份\`，如需放回请用导入页转成 FLAC 16bit 或 MP3）。

### 4. 导入转码
- ffmpeg 使用 `imageio_ffmpeg` 自带二进制（`imageio_ffmpeg.get_ffmpeg_exe()`，不在 PATH 也没关系）；
- MP3：libmp3lame，固定 44.1kHz 立体声，码率 128/192/320k，保留 ID3（id3v2.3）；FLAC 16bit：`-sample_fmt s16`，采样率/声道裁剪到 ≤44.1kHz/≤2；复制：原样复制；
- 上传先落 `data\uploads\`，再统一转码写 `F:\` 根目录；逐文件返回结果，单个失败不影响其他。

### 5. 音频输出与 HID 按键
- `pycaw`（Core Audio）枚举端点、切换默认设备（IPolicyConfig 三场景）、读写端点音量/静音；
- `hidapi` 打开 `HID\VID_4C4A&PID_4155&MI_04`（消费者页 usage_page=0x0C），按实际 Report Descriptor（16bit 输入报告）解析：bit0 音量+、bit1 音量-、bit2 静音、bit3 播放/暂停、bit4 下一曲、bit5 上一曲、bit14/15 Play/Pause；后台线程自动重连，事件带自增 seq 供前端每 500ms 轮询。

### 6. 备份目录约定（`D:\伽声耳机管理\backups\`）
- 顺序备份：`rootdir_<YYYYmmdd_HHMMSS>.bin` + `.json`（清单）；
- 曲库备份：`library_<YYYYmmdd_HHMMSS>\` 目录（音频文件副本 + `manifest.json`）。

### 7. 扫描 / 重新连接设备（`POST /api/device/scan`）
- 流程：清缓存 → 强制重新探测（注册表 USB 设备 → `Win32_DiskDrive` CIM 匹配 USBSTOR 磁盘 → `IOCTL_STORAGE_GET_DEVICE_NUMBER` 映射盘符 → 体积/卷信息 → FAT32 摘要 → `Win32_SoundDevice` USB 声卡 → HID 按键接口）→ 重置并重启 HID 监听线程等待重连。首次探测未就绪时在 `wait` 秒（默认 3 秒，上限 10 秒）内每 ~0.5 秒重试一次，设备插入并挂载就绪（`connected && drive && filesystem && fat32.supported && raw_access`）即提前返回；设备在线时实测约 0.5~0.7 秒返回。
- 返回 `connected / drive / entry_count / raw_access / usb_audio / keys` + `scan{found, complete, attempts, elapsed_sec, checked_at, hid, title, message, steps}`，`message/steps` 为面向用户的中文结果说明与排查步骤。
- 健壮性：`device.py::_run_ps` 优先使用绝对路径 `C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe`（不依赖 PATH），失败再回退 `powershell`，并保留 utf-8 → gbk → mbcs 的解码兜底，避免从非标准环境启动服务时 CIM 查询为空、误报“已插入设备但未匹配到对应磁盘”。

---

## 五、目录结构

```
D:\伽声耳机管理\
├── app.py                 Flask 入口（注册 5 个 Blueprint、启动/关闭后台监听、错误信封）
├── config.py              路径/端口/设备 VID·PID 常量
├── run.bat                一键启动（Python + 自动打开浏览器）
├── create_shortcut.ps1    创建桌面快捷方式
├── requirements.txt       依赖清单
├── assets\icon.ico        应用图标（tools\make_icon.py 生成）
├── backend\
│   ├── state.py           通用 JSON 原子读写（data\*.json）
│   ├── device.py          设备发现（注册表+CIM+卷 IOCTL）、卷信息、FAT32 摘要、安全弹出
│   ├── fat32.py           FAT32 BPB/簇链/LFN 解析、整组搬移重排、回读校验（纯逻辑，可单测）
│   ├── order.py           真实顺序读取、预览/草稿、备份写盘、回滚、历史
│   ├── device_api.py      /api/device/*、/api/order/*
│   ├── library.py         曲库扫描、元数据解析、兼容性规则、标注合并、缓存
│   ├── transcode.py       上传落盘、ffmpeg 转码、回读校验、导入编排
│   ├── library_api.py     /api/library/*、/api/import/*、/api/backup/*、/api/backups
│   ├── library_delete.py  曲库删除：安全名校验、逐首删除、缓存同步、删除日志（data\library_delete_log.json）
│   ├── audio.py           输出设备枚举/默认切换/音量/静音/媒体键发送（pycaw）
│   ├── hid.py             HID 监听线程（hidapi）+ 描述符解析 + 自动重连
│   ├── system_api.py      /api/audio/*、/api/keys/*
│   ├── music_store.py     在线音乐本地数据：搜索历史 / 我喜欢 / 最近播放（SQLite，data\music.db）
│   ├── music_settings.py  在线音乐下载设置：下载位置 / 转码策略 / 覆盖同名（持久化 data\music_settings.json）
│   ├── music.py           在线音乐：musicdl 客户端管理、曲目注册表、SSE 搜索、试听流/封面/歌词、下载到本机、重放解析
│   ├── music_transfer.py  在线音乐存到耳机传输队列（解析→下载→识别→转码→容量/重名/24bit→写入→回读校验→追加顺序末尾）
│   ├── music_api.py       /api/music/* 薄路由层（Blueprint name=music）
│   └── music_transfer_api.py /api/music/earphone/* 薄路由层 + SSE 进度（Blueprint name=music_transfer）
├── frontend\              index.html + app.css + app.js（原生 JS 单页，无 CDN；在线音乐页与底部播放条扩展）
├── data\                  运行时状态（library_cache、library_meta、keymap、keys_state、order_plan/history、uploads；music.db、music_settings.json、music_tmp\、music_covers\、music_transfer_records.json、library_delete_log.json）
├── downloads\             在线音乐下载到本机的歌曲（<音源简称>\<歌名 - 歌手>.<ext>）
├── backups\               备份
├── docs\                  接口约定.md、在线音乐使用说明.md、screenshots\（联调截图）
├── tests\                 单元/接口/UI 自测与联调脚本（含 test_music_settings.py、test_music_store.py、test_music_api.py、test_music_transfer.py、test_music_transfer_api.py；曲库删除：test_library_delete*.py、library_delete_*.py）
└── tools\make_icon.py     图标生成脚本
```

接口契约详见 `docs\接口约定.md`；在线音乐功能的用户操作说明详见 `docs\在线音乐使用说明.md`。

---

## 六、自测与验收记录（本机实测）

| 测试 | 命令 | 结果 |
| --- | --- | --- |
| 单元/接口测试（设备·顺序·曲库·转码·音频·HID·扫描） | `python -m pytest tests/ -q` | 30 passed（含 `tests/test_scan.py` 12 项：PowerShell 绝对路径、在线即返、3 秒重试插拔、未找到 5 条排查步骤、受限分支、`reconnect_keys`、扫描接口） |
| 音频/HID 专项 | `python tests\test_audio_hid.py` | PASS=38 FAIL=0（真实切换默认输出到 Realtek 并恢复、真实读写 USBAudio1.0 端点音量/静音并恢复、HID 打开成功） |
| HTTP 全接口联调（服务 5002 运行时） | `python tests\e2e_api.py` | PASS=51 FAIL=0（含 `POST /api/device/scan`：connected=true、drive=F:、entry_count=49、raw_access=true、usb_audio 正常、keys.connected=true、scan.complete=true、在线快速返回） |
| 无头 Chrome 逐页 UI 联调 + 截图 | `python tests\e2e_ui.py` | PASS=36 FAIL=0（含总览「扫描设备」「重新连接设备」按钮：点击显示“正在扫描…”且禁用、完成后 toast 与设备卡/按键接口/49 条目/上次扫描信息、再点「重新连接设备」按键监听仍在线、各页刷新正常；控制台 0 SEVERE） |
| 真实写盘重排实测 | 移第 6 首到最前 → 回读校验 → 回滚 | 写后 raw 顺序==目标、Windows 可列全 48 文件、LFN 校验全通过、采样文件 MD5 不变、回滚后顺序还原；联调产生的测试备份与历史已清理 |

> 截图见 `docs\screenshots\`（01 总览、02 曲库、03 详情抽屉、04 试听播放中、05 播放顺序、06 预览弹窗、07 导入、08 音频输出、09 按键映射、10 模拟按键事件、11 备份）。

---

## 七、常见问题

- **Q：为什么「播放顺序」里不是按名字排序的？** 因为它显示的是 U 盘 FAT 根目录的原始条目顺序，也就是耳机机内实际播放顺序；曲库页才提供按名称/时长/大小/兼容性排序。
- **Q：重排会不会破坏文件？** 不会动文件内容与簇链，只搬移根目录里的条目（LFN+8.3 整组）；写前必备份，写后回读校验，失败自动回滚，历史里还能随时回滚到任意一次备份。
- **Q：为什么默认按键映射是「不执行动作（仅记录）」？** Windows 本身会响应耳机媒体键，默认不重复执行；需要按键控制网页试听或系统音量时到「按键映射」页改下拉即可。
- **Q：怎么添加/重新连接设备（插入耳机后页面没反应）？** 在总览顶栏、设备卡或侧栏左下角点「扫描设备」或「重新连接设备」：扫描会在 3 秒内每 0.5 秒重试探测，插入后自动识别并刷新曲库/顺序/音频/按键状态；若仍找不到会弹出中文排查步骤（检查数据线是否支持数据、换 USB 口直连、保持耳机开机后重插、无需安装驱动）。
- **Q：安全弹出后怎么办？** 弹出会卸载 `F:` 卷，界面会提示已弹出；重新插拔耳机后点「扫描设备」即可恢复。
- **Q：转码写 F: 会不会覆盖已有歌曲？** 默认不覆盖，重名自动加 ` (2)`。
- **Q：曲库页删除歌曲是怎么删的？能恢复吗？** 曲库页行内勾选 / 全选后点「删除」或「删除所选（n）」，二次确认（列出文件名、大小、数量，红字提示永久删除）后从耳机 U 盘 F: 永久删除，不进回收站、不自动备份；误删只能靠导入转码或在线音乐重新下载 / 存入恢复。删除记录写 `data/library_delete_log.json`；传输队列进行中删除按钮置灰禁删（后端 409 拦截）；删除只移除选中曲目，不调整其它歌曲顺序。
- **Q：备份全量曲库要多久？** 约 626MB，实测连续读速受 USB 接口影响，通常 1–3 分钟内完成（期间页面按钮处于 loading 状态，请勿关闭）。
- **Q：在线音乐搜不到歌 / 播放失效怎么办？** 多为到音乐平台接口的网络波动：换关键词、换音源重试；在线试听链接过期后页面会提示重新搜索，手动重新搜索即可。详见 `docs\在线音乐使用说明.md`「常见问题」。
- **Q：在线音乐的「下载」存到哪里？** 默认存本机 `downloads\`；可在在线音乐页搜索栏下方切换「本机 / 耳机 U 盘」，选择保存到 `data\music_settings.json`，刷新 / 重开程序保持。切到耳机 U 盘后，「下载」直接进入耳机传输队列（不写本机 downloads）；「存到耳机」按钮始终直存耳机。未连耳机时不会静默写本机，提示条可重试扫描或改存本机。
- **Q：在线音乐会不会动到耳机上已有的歌曲和顺序？** 不会。新存入的歌曲只追加到播放顺序末尾，已有歌曲的文件内容与相对顺序不被改动；收藏、历史、下载记录只保存在本机项目目录。