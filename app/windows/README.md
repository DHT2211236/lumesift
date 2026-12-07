# 拾光 2.3 Windows：开发与打包验收

目标是 Windows 11 x64；Windows 10 22H2 x64 必须单独验收。当前已补齐双进程打包入口，但**尚未通过 Windows 真机运行验证，不是安装版**。沿用 `app.py` / `static`，不修改业务、不自动安装、更新或下载依赖，不运行旧 `启动_Windows.bat`。

Windows Codex 接手请从下方「Windows x64 验收构建」开始，再执行 `QA.md`。共享盘的 `WIN-PORT-02` 是接手任务，不需要用户转述。下面的薄壳步骤只用于源码调试，不替代原生构建。

## 源码调试（按需）

在 Windows 本地解压交接包，从项目根目录运行。不要读取现有照片、凭据或安装数据，不要运行旧 Windows BAT。

1. 核查 Python 3.11 x64、.NET Framework 4.8、WebView2 Evergreen x64；创建新的 Windows 开发虚拟环境。**不得复用/拷贝 macOS `.venv`、vendor、原生库或整套运行环境。** 安装后端 Windows 最小运行依赖应遵从后端负责人的已确认清单，不直接把包含 GPU/模型整套依赖的 `requirements.txt` 当作薄壳最小清单。
2. 在该环境中准备 `pywebview==6.2.1`。例如已有独立环境的解释器位于 `.venv-windows\Scripts\python.exe` 时，执行 `".venv-windows\Scripts\python.exe" -m pip install "pywebview==6.2.1"`；这条是后续 Windows 端的依赖准备命令，本轮未执行任何安装。
3. 先用下列命令执行模拟检查，再启动真实测试入口。结果分别记录为“自动契约检查”和“Windows 真机验收”，不能混写为通过。

```bat
set "SHIGUANG_WINDOWS_PYTHON=%CD%\.venv-windows\Scripts\python.exe"
set "SHIGUANG_WINDOWS_TEST_WORK=%CD%\..\work\windows-phase1-20261107"
"%SHIGUANG_WINDOWS_PYTHON%" -B -m unittest discover -s windows\tests -p "test_*.py" -v
windows\start-dev.cmd --help
windows\start-dev.cmd --data-dir "%SHIGUANG_WINDOWS_TEST_WORK%\runtime-desktop"
```

若 Windows x64 Python 尚未就绪，先准备并核对架构。这些源码调试命令不会生成安装器。正式版数据目录另按 `%LOCALAPPDATA%\Shiguang` 设计。

## 开发依赖与入口

在已准备好的独立 Windows x64 环境中运行：

| 项目 | 最小要求 / 本阶段边界 |
| --- | --- |
| Python | x64 Python 3.11+；建议本阶段使用 3.11，须包含 tkinter 以走现有文件夹选择回退 |
| 原有 Flask 业务 | 使用项目现有、经 Windows 依赖负责人核查的环境。壳直接运行 `app.main()`，没有单独精简后端依赖，也不安装 `requirements.txt` |
| 桌面壳 | `pywebview==6.2.1`（本阶段核对的已发布接口）；其 Windows 传递依赖包括 pythonnet、proxy_tools、bottle、typing_extensions |
| Windows 原生组件 | .NET Framework 4.6.2+，建议 4.8；Microsoft Edge WebView2 Evergreen Runtime x64。安装 Edge 浏览器不等于已具备运行时 |
| 进程管理 | Python 标准库 ctypes + Windows Job Object，无额外进程管理包 |

本次未安装任何依赖、构建或启动真实 App。WebView2 缺失时显示中文安装指引与[微软官方地址](https://developer.microsoft.com/en-us/microsoft-edge/webview2/)，不自动下载，不回退 IE/MSHTML。pywebview 缺失/版本不符、pythonnet/.NET 加载失败也显示中文提示。运行时注册表检查仅针对 Evergreen；本阶段不支持自带 Fixed Version Runtime。

在 CMD / Windows Terminal 中先进入项目的 `lumesift\app` 源码目录，再运行（路径可含中文与空格，解释器变量不带内层引号）：

```bat
set "SHIGUANG_WINDOWS_PYTHON=C:\开发 环境\Scripts\python.exe"
windows\start-dev.cmd --data-dir "C:\拾光 测试\phase1-空白数据"
```

变量未指定时，仅使用已有的项目 `.venv\Scripts\python.exe`；没有则报错。也可直接执行：

```bat
"C:\开发 环境\Scripts\python.exe" -B "windows\desktop.py" --data-dir "C:\拾光 测试\phase1-空白数据" --port 5073
```

`--data-dir` **仅是开发测试入口的隔离要求**：每个测试实例使用独立的空白目录，不指向现有 `var`、安装版数据、照片目录或凭据目录。相对参数按调用终端当前目录解析；建议使用绝对路径。业务数据、`windows-backend.log` 和 `webview2/` 浏览器配置均落到该目录，源码资源从脚本自身位置定位。不会读取安装记录、替用户迁移数据或自动选择正式数据目录。

开发子进程清除继承的 `PIC_SELECTER_*`、`SHIGUANG_*`、`ARK_*`、`OPENAI_*` 等业务配置，再明确将请求日志、评分缓存、调度历史/预算、HF/Torch 缓存环境路径和临时目录指向隔离目录。源码根目录若存在 `backend.env`，会在读取内容或启动后端前中文拒绝；请用不含该文件的测试源码副本，不会替用户搬动或删除配置。此措施不是文件系统沙箱：业务代码自身的模型目录/缓存迁移仍由后端负责人核查，不据此声称全部业务写入已跨平台隔离。

面向用户的正式版数据位置是 `%LOCALAPPDATA%\Shiguang`。以下验收构建单独使用 `%LOCALAPPDATA%\Shiguang Validation`，不接管已有数据。数据迁移不在本阶段。

## Windows x64 验收构建（由 Windows Codex 执行）

把源码解压到本地磁盘（不要在 SMB 上安装或运行）。使用 Windows x64 Python 3.11、.NET Framework 4.8 和 Microsoft Edge WebView2 Evergreen x64。另从 [ExifTool 官方](https://exiftool.org/install.html) 下载并解压 Windows 64 位版（保留 `exiftool_files`），需要安装器时准备 [NSIS 3.x](https://nsis.sourceforge.io/Download)；没有 NSIS 可先生成目录版。

```bat
py -3.11 windows\prepare_cpu.py --venv C:\Shiguang-dev\cpu311
C:\Shiguang-dev\cpu311\Scripts\python.exe -B -m unittest discover -s windows\tests -p "test_*.py"
C:\Shiguang-dev\cpu311\Scripts\python.exe windows\build_windows.py --output C:\Shiguang-dev\build-01 --exiftool C:\Shiguang-dev\exiftool
C:\Shiguang-dev\cpu311\Scripts\python.exe windows\smoke_windows.py --app C:\Shiguang-dev\build-01\dist\Shiguang --work "C:\Shiguang-dev\验收 01"
```

- `prepare_cpu.py` 只创建新环境，使用已按 CPython 3.11 Windows x64 解析的 CPU 清单。对共享 `cv2` 命名空间只装 contrib wheel，替代两种 OpenCV 别名。依赖的现场安装、二进制 ABI 和实际推理仍需验证。没有 NVIDIA 也应能准备 CPU 环境；不保证 CPU 性能。
- [PyInstaller](https://pyinstaller.org/en/stable/) 不跨平台构建。`shiguang.spec` 把 `Shiguang.exe` 与 `ShiguangBackend.exe` 放到同一目录、共享 `_internal`。桌面壳负责界面，后台 EXE 区分服务、解码和 multiprocessing。加 `--nsis "C:\…\makensis.exe"` 可生成未签名的用户级验收安装包；卸载保留任务、设置和照片，不递归删除应用数据。
- 这不是完整专家／深度发行包：模型和 macOS vendor 没有随包分发，FGAesQ 源码不进入冻结包。DINOv2 等模型必须在隔离 Windows 数据区按许可准备并验证；现有 FGAesQ 代码和权重尚未核实再分发权，InsightFace 的代码与预训练权重也必须分别核对。确认授权或经用户同意替换并复测之前，不能称三模式完整可用。不要把缺失模型视为评分或分组成功。
- 自动冒烟先生成无个人信息的 JPEG，测试后台启动、退出保存握手、隔离解码和 ExifTool 中文路径的星级读写。该冒烟测试不等于真实任务的断点恢复已通过。随后在标准用户和无独立 Python 的干净 Windows 11 x64 环境按 `QA.md` 真机验收。没有 Win10／ARM64 证据不标支持。不调用付费 API，不动原照片或现有任务。

只有显式指定下面参数才进入浏览器开发回退，允许没有 pywebview/WebView2 的环境调试现有 Flask：

```bat
windows\start-dev.cmd --data-dir "C:\拾光 测试\phase1-浏览器数据" --browser
```

浏览器标签关闭不会停止服务，必须保留控制台并按 Ctrl+C；保存失败时控制台继续等待，可处理完任务后重试。不要通过关闭控制台或任务管理器代替正常退出。

## 启停与桥接边界

- 固定绑定 `127.0.0.1`，默认端口 5073（旧启动器默认 5058），允许 `--port`。已占用则拒绝启动，不接管已有服务、不按端口/PID 搜索杀其他实例。
- `windows-shell.lock` 使用 Windows 非阻塞字节锁。同一数据目录即使使用不同端口也拒绝第二实例；锁文件可以保留，真正互斥来自打开的句柄。保存失败且后端仍活着时继续持锁，只有本次后端退出后释放；再次正常启动不会因遗留文件被误阻止。该锁只协调本开发壳，不代表其他旧入口也遵守。
- 本次子进程先等待父进程握手，被加入带 `KILL_ON_JOB_CLOSE` 的独立 Windows Job 后才导入后端。WSGI 包装附加实例响应头，配合 `/api/version` 的产品、版本、数据目录校验；仍复用原 `app.main()` 初始化和 Flask 行为。
- 关闭修改请求只发送到 `/__shiguang_windows/<本次随机实例>/prepare`，使用由私有管道传递、与公开实例响应头不同的随机令牌。wrapper 在进入现有 view **之前**校验路径、方法和令牌，验证通过才将请求路径改写到既有 `/api/data_directory/prepare`；其他 Windows 实例拒绝未知控制路径，旧后端没有该路由。壳禁止直接 POST 到共享 prepare 路径，避免 GET 身份检查后端口替换造成误修改。响应身份校验继续保留；此协议处理实例误接管，不作为对本机恶意服务的安全边界。
- 正常关窗通过该实例控制入口复用暂停任务、等待断点和保存会话/注册表的现有能力。它会取消/暂停正在分析的任务；不会触发目录搬迁。**接口冲突、超时、网络异常或未明确确认保存时，closing 返回 False，保留窗口和后端。** 写星、导出、分组、补评期间需先完成/停止相应操作。同步等待最长约 30 秒，开发壳此时可能暂时无响应。
- 保存失败后部分任务可能已进入 `part-paused` / `cancelled`，薄壳不自动恢复分析，也不释放仍在使用的数据目录互斥锁。现有页面会在工作线程收尾后提供“继续任务”或任务文件夹的继续入口；处理磁盘/保存问题后可重试关闭。后端 prepare 写入围栏释放与 TypeError 等序列化异常修复由后端作者负责，薄壳捕获失败并保留重试能力；这些恢复按钮和真实断点语义仍需真机联合验收。
- 保存通过后，停止管道请求后端正常退出；5 秒未退出则关闭 Job 回收本次进程树，再等待至多 5 秒确认。启动失败、GUI 初始化异常也清理本次 Job。父壳被强制杀死会由 Job 回收后端，但**异常退出不等于安全保存**，不能保证最后一次操作已持久化。
- 不暴露新的 JS/Python 文件访问桥。现有网页在无 `window.webkit` 时走后端 `/api/browse_folder`（Windows tkinter）与统计 Blob 下载；壳开启下载支持。原生数据目录切换仍属于 macOS 桥，Windows 本阶段不提供该按钮的原生能力；不要据此认定完整功能已跨平台。
- WebView2 用户配置位于隔离目录中，正常退出的原生 WebView2 进程回收仍须真机核查。后端 Unix 专用调用与其他业务兼容性由后端负责人处理。

## 自动检查与真机验收入口

只跑标准库测试，不加载真实 `app.py`、用户照片、安装数据或凭据：

```bat
set "SHIGUANG_WINDOWS_TEST_WORK=C:\拾光 测试\phase1-测试产物"
"%SHIGUANG_WINDOWS_PYTHON%" -B -m unittest discover -s windows\tests -p "test_*.py" -v
windows\start-dev.cmd --help
```

这些是模拟/静态契约检查；即便在 Windows 上通过也不代表 WebView2 真机通过。`SHIGUANG_WINDOWS_TEST_WORK` 未指定时，测试临时文件落到项目同级 `work/windows-phase1-20261107/`；正常测试后移除仅由测试创建的临时 fixture。

真实验收入口为 `windows\start-dev.cmd --data-dir "<新建隔离目录>"`。在 Windows 11 x64 和 Windows 10 22H2 x64 **分别记录** OS、Python/pywebview/pythonnet/.NET/WebView2 版本，逐项留存截图、控制台结果、隔离日志与进程/端口检查：

| 必验场景 | 通过标准 |
| --- | --- |
| 首次启动、资源定位 | 从不同 CWD、中文/空格/含 `!` 的项目与解释器路径启动；加载原有首页；版本响应的 data_root 等于隔离目录 |
| 缺依赖 | 分别缺 pywebview、WebView2、pythonnet/.NET 时出现可读中文提示；无静默 IE 降级、无自动安装、无遗留后端 |
| 正常关闭 | 保存接口确认成功后窗口退出；本次 Python/工作子进程退出，端口释放；无关实例不受影响 |
| 同数据目录双实例 | 用不同端口打开同目录，第二实例中文拒绝；保存失败时仍互斥；首实例退出后能重新启动 |
| 保存失败保留 | 用测试故障让 prepare 返回 409、超时/断连或 TypeError 保存失败；窗口与后端继续存活，提示中文；核对后端围栏释放、页面继续入口，解除故障后再次关闭及下次启动成功 |
| 活动任务 | 只用授权测试素材验证暂停+断点、重新打开可恢复；写星/导出/分组/补评阻止关闭。不能用普通 Mock 替代这些真实保存检查 |
| 启动失败与崩溃 | 缺后端依赖、端口冲突、启动超时、GUI 异常均清理自有 Job；另测强杀父壳后无自有孤儿进程；明确异常保存不保证 |
| GET 后端口被替换 | 在身份 GET 通过后更换服务，确认发往随机控制路径的请求不会调用另一个实例或旧后端的 prepare，窗口保留并提示失败 |
| 页面回退 | 文件夹选择取消/确认、中文路径、统计 JSON 下载、外链与剪贴板在 WebView2 上实际可用；不操作现有用户素材 |
| 浏览器回退 | 无 WebView2/pywebview 仍能显式 `--browser`；关标签不停止服务，Ctrl+C 成功保存后停止；保存失败保留控制台服务 |
| 两个版本系统 | Windows 11 与 Windows 10 22H2 各自完成上述项目；不能互相替代验收结论 |

## 资料与许可交接（2026-11-07）

- [pywebview 6.2.1 接口源码](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/__init__.py)、[事件与初始化](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/window.py)、[Windows 引擎说明](https://github.com/r0x0r/pywebview/blob/6.2.1/docs/guide/web_engine.md)：采用 create_window/start、initialized/closing 事件、WebView2；不引入另一套前端。官方文档站本次返回 403，改用已发布标签源码核对，未验证真实原生 ABI。
- [pywebview Windows 引擎选择](https://github.com/r0x0r/pywebview/blob/6.2.1/webview/platforms/winforms.py)：即使要求 edgechromium，仍须防御旧引擎回退，因此注册表预检加 initialized renderer 拒绝保护。
- [微软 WebView2 分发与检测](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution)：采用用户级/机器级 Evergreen 注册表检测与手动安装提示；未假设 Windows 11 必有运行时，不捆绑固定运行时或安装器。
- pywebview 是 [BSD-3-Clause](https://github.com/r0x0r/pywebview/blob/6.2.1/LICENSE)，pythonnet 为 MIT；新增运行链还有 bottle/proxy_tools 等传递依赖，正式打包须对最终确切版本核对许可证、通知与原生 DLL。WebView2/.NET 属微软分发条款，需在打包阶段核查运行时再分发与更新策略。本阶段不做再分发、不引入付费服务；未来签名/安装器及原有模型依赖的许可不在本壳验收范围内。
