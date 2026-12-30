# 给 MainAgent：你负责的模块 + 接口约定

你认领了【后端：电脑音频输出控制 + 耳机 HID 按键监听/映射】，完整接口契约见同目录 `接口约定.md`（C 节 + 统一约定 + 响应信封）。

你只写这 4 个文件（其他文件由子 agent / Organizer 负责，不要动）：
- `D:\伽声耳机管理\backend\audio.py`
- `D:\伽声耳机管理\backend\hid.py`
- `D:\伽声耳机管理\backend\system_api.py`（Flask Blueprint 变量 `bp`，路由写全路径 `/api/...`；`app.py` 用 `app.register_blueprint(bp)` 注册）
- `D:\伽声耳机管理\tests\test_audio_hid.py`

已确认环境：
- Python：`C:\Users\庞健鹏\AppData\Local\Programs\Python\Python310\python.exe`；已装 `comtypes 1.5.1`、`pycaw 20260927`、`hidapi 0.16.0`、`flask 3.1.3`。
- `pycaw.utils.AudioUtilities.GetAllDevices()` 可枚举端点；当前 Active 播放端点有："H27T22S (NVIDIA High Definition Audio)"、`扬声器 (Realtek(R) Audio)`、`扬声器 (USBAudio1.0)`（id `{0.0.0.00000000}.{60aca6e8-983e-4da2-95d6-44fb86845613}`，即耳机 USB 声卡）、`耳机 (3- VGN ZHOU)`。`is_headphone` 按名称包含 `USBAudio` 判断。
- HID 设备：`hid.enumerate(0x4C4A, 0x4155)` 返回 1 条，interface_number=4，usage_page=12（消费者控制 0x0C），usage=1，path=`\\?\HID#VID_4C4A&PID_4155&MI_04#8&c4d44eb&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}`。消费者页按键 usage：0xB0 播放/暂停(Play)、0xB1 下一曲(Scan Next Track)、0xB2 上一曲(Scan Previous Track)、0xB3 Stop、0xCD Play/Pause、0xE2 Mute、0xE9 Volume Up、0xEA Volume Down（0x00 为释放，忽略）。
- 可用 `backend.state.load_json / save_json`（读写 `D:\伽声耳机管理\data\<name>.json`），映射存 `state.save_json("keymap", {...})`。

实时性说明：HID 设备句柄以独占/共享方式打开后若影响系统媒体键，可在测试后及时关闭；监听线程用 daemon 线程，退出安全。前端每 500ms 轮询 `GET /api/keys/events?since=<seq>`，服务端把 `preview_*` 动作留给前端执行，`volume_*`/`mute` 服务端直接对当前默认输出设备执行。

完成后请把：实现摘要、实测命令与结果（真实设备切换/音量/静音是否生效、HID 是否打开成功、simulate 结果）、与契约的偏差（没有就写无）回给我（作为你最终回复即可）。