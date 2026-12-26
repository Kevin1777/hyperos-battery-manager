**HyperOS Battery Manager · 应用省电批量管理**

通过 ADB 操作手机原生省电页面的 Windows 桌面工具。适合需要批量检查、修改 HyperOS 应用后台策略的用户，无需 root。

支持以下功能。

- 从连接的手机加载主空间应用，读取后补全应用名称。
- 批量设置无限制、智能限制、后台超过十分钟关闭。
- 分别显示建议档位、已确认档位和检查结果。
- 点击表头升序或降序排序，保留多选，支持名称和包名搜索。
- 单项失败重试一次，仍失败则记录原因并继续。
- 锁屏时暂停，保存原档位、结果和续跑记录。
- 按批次恢复原设置，独立区分未读取与未读出。

已在小米 14、HyperOS `OS4.0.2.0.XNCCNXM` 中文系统上验证。其他系统版本、语言、主题和机型尚未验证。此工具依赖特定的系统页面与界面结构，更新系统后可能需要适配。

在 Windows 上准备 Python 3.10 或更新版本、Tkinter，以及可通过 PATH 调用的 `adb`。ADB 来自 [Android SDK Platform-Tools](https://developer.android.com/tools/releases/platform-tools)，连接和授权步骤见 [Android 官方 ADB 文档](https://developer.android.com/tools/adb)。

在项目目录运行以下命令安装依赖。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe battery_manager.py --gui
```

也可以在安装依赖后双击 `launch.cmd`。

1. 连接手机、开启 USB 调试并在手机上允许电脑调试，解锁屏幕。
2. 点击“加载手机应用”。初始名称显示包名，默认建议为智能限制。加载列表不会更改应用设置。
3. 点击“核验所有未确认”，或多选后点击“读取所选现状”。应用名称与实际档位会更新。
4. 按需要排序、搜索和多选，选择目标档位，点击“批量设置所选”。
5. 查看逐项结果。失败项可单独重试，也可以使用“继续上次未完成”。

“建议档位”与“已确认档位”独立显示。建议值不是手机当前值，也不会自动应用。已确认档位来自上次读取或验证记录，重新读取可以刷新。

操作过程中会持续切换手机上的设置页面。请保持手机解锁，避免同时操作手机。批量更改可能中断后台消息、定位、播放、下载或设备连接，应按个人用途选择。

应用清单、设备序列号、原档位和结果保存在本地 `data/`，该目录已被 `.gitignore` 排除。项目不包含任何个人手机的清单、日志、截图、APK 或调试转储，也不会主动上传这些运行数据。

以下命令可用于只读检查和开发验证。

```powershell
python battery_manager.py --scan
python battery_manager.py --package org.example.app
python battery_manager.py --serial YOUR_ADB_DEVICE_ID --package org.example.app
python battery_manager.py --gui-check
python -m unittest discover -s tests -v
```

`--scan` 只保存应用列表。单应用命令只读取档位，添加 `--set 0`、`--set 1` 或 `--set 2` 才会执行更改。`--roundtrip` 会实际更改并恢复设置，适合开发测试。

部分系统组件不提供可识别的通用档位，工具会保留未读出状态。分身的独立读取与写入尚未验证，当前应用加载功能只列出主空间。自动批量设置仅支持前三档，“禁止后台运行”不在自动写入范围。原值为该档位时，恢复功能需要在手机原生页面处理。

部分 HyperOS 版本的无障碍信息会将所有选项报告为未选中。工具在这种情况下读取截图中的蓝色勾选标记。无法唯一识别时会停止该项操作，不会根据建议值猜测实际档位。

当前仓库公开源代码，尚未指定开源许可证。
