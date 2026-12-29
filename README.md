# 紫光同创 Pango MCP

> 作者：玄戈星算（西安）科技有限公司
>
> 联系邮箱：contact@xgxs-tech.com
>
> 许可证：[MIT](LICENSE)

面向支持 MCP 的通用智能体与开发工具的本地 stdio MCP，封装紫光同创 **Pango Design Suite 2024.2** 的工程创建、增量构建、比特流生成、日志和产物查询，以及基于官方 Tcl 批处理接口的板卡操作（JTAG 扫链/回读、SRAM 下载、Flash 操作、调试核命令）。

当前实现不依赖第三方 Python 包，使用 Python 3.11 或更高版本即可启动。默认只允许操作 `--workspace` 指定的工作区。

## 环境要求

- Windows 11 或兼容的 Windows 环境；
- Pango Design Suite 2024.2；
- Python 3.11 或更高版本，运行 MCP 服务不需要额外 Python 包；
- Node.js 18 或更高版本，仅用于运行 `configure.mjs` 配置助手；
- 可选的 USB Cable II 与受支持板卡，用于 JTAG、下载和 FLA。

## 当前能力

| 工具 | 作用 | 是否修改状态 |
|---|---|---|
| `pango_environment` | 探测 `pds_shell.exe`、版本、许可文件和可用动作 | 只读 |
| `pango_project_create` | 创建 `.xg-pango/project.json` 与可读 `setup.tcl`；可用 `fic` 注册 Fabric Debugger 调试核配置（`add_fic`） | 写新工程配置 |
| `pango_project_inspect` | 读取管理工程或已有 `.pds` 的器件、顶层、源文件、约束、`fic` 和产物 | 只读 |
| `pango_build` | 异步调用 PDS 执行 `compile`、`synthesize`、`dev_map`、`pnr`、`gen_bit_stream` 等 | 写工程构建产物 |
| `pango_job_status` | 返回状态、步骤、退出码、错误、警告、日志尾部和产物 | 只读 |
| `pango_job_cancel` | 终止当前 MCP 进程启动的 `pds_shell` 子进程 | 取消任务 |
| `pango_job_list` | 列出当前及持久化的任务记录 | 只读 |
| `pango_hw_scan` | `cdt_cfg_shell` 批处理扫链并回读器件 ID/UserCode/状态寄存器 | 只读硬件识别 |
| `pango_hw_program` | `.sbit` 下载到 FPGA SRAM（`cfg_program`，可选 `cfg_verify`） | 破坏性，需逐次授权 |
| `pango_hw_flash` | Flash scan/program/erase/verify/readback（JTAG 间接或 SPI 直连） | 破坏性，需逐次授权 |
| `pango_hw_execute` | 白名单 `cfg_*` / `dbg_*` Tcl（FLA≈ILA、DVIO≈VIO、JTAG-to-AXI 等） | 含写操作时需授权 |
| `pango_hw_fla_list` | 只读查询 FLA 调试核：解析工作区 `.fic`（调试核/通道/总线/深度/触发单元），并在 `cdt_dbg` 中扫链、导入 FIC、查询每个调试核的实时总线 | 只读 |
| `pango_hw_fla_capture` | 结构化参数的一次 FLA 抓取：扫描 → 导入 `.fic` → 配置总线/采样/触发单元/触发条件/存储条件 → `dbg_fla_run`/`dbg_fla_trig_immd` → 等待 → 导出波形到 `.xg-pango/fla/` | 改变调试核状态，需授权 |

`action="all"` 映射为 `gen_bit_stream`，由 PDS 自动执行缺失的前置阶段。

## 边界

- 当前只支持 Windows 和 Pango Design Suite 2024.2（`pds_shell.exe` 构建；`cdt_cfg_shell.exe`/`cdt_dbg.exe` 硬件）。
- 硬件后端为官方 Fabric Configuration 终端与 Fabric Debugger Tcl 批处理（Fabric Configuration User Guide V3.1 第 4.4–4.6 章、Fabric Debugger User Guide V2.5 第 6 章）。只读扫链与器件回读已于 2026-12-29 在真实 PG2L100H 板卡验证（`tests/integration_hw.py`，PASS_REAL_PANGO_HW）。
- SRAM 下载为易失配置，断电后由 Flash 重新启动；Flash 冷启动是否成功须由用户实际断电观察，DONE 不能替代。下载/擦除/复位等破坏性操作需用户逐次授权。
- 白名单排除一次性编程与不可逆操作：`cfg_program_user_efuse`、`cfg_efuse_lock`、`cfg_debug_operate` 模式 48/49（禁用 JTAG）。`source`、`cfg_close`/`dbg_close` 不允许出现在脚本中（连接与关闭由 MCP 自动补全）。
- `pango_hw_execute` 每行一条命令，禁止 `$`、`[`、`]`、`;`、反斜杠；同一脚本不得混用 `cfg_*` 与 `dbg_*`。
- `cdt_dbg` 批处理扫链和 Tcl 命令出错时会弹出官方确认/错误对话框；MCP 为 dbg 任务启动 `jtag_dialog_watcher.ps1`（UI Automation）自动点击 OK/确定 以放行官方批处理流程，硬件证据仍取自工具日志。任务结束后自动清理残留 `cdt_dbg` 进程。
- 硬件任务互斥：同一工作区通过 `.xg-pango/hardware.lock/owner.json` 取得跨 MCP 进程独占租约，同一时间只允许一个紫光硬件任务；检测到 Fabric Debugger/Configuration GUI（`cdt_dbg.exe`/`cdt_cfg.exe`）占用时拒绝启动。任务开始前会复位残留 JtagServer（端口 65420），避免连到正在退出的服务导致空扫链。租约在正常完成、取消、超时或异常退出后释放；进程崩溃留下的失效锁会在确认持有 PID 已结束后清理。该锁仅覆盖同一工作区的 Pango MCP，不替代后续跨 AMD/Pango 的公共硬件监督层。
- 超时和取消清理：任务启动前记录已有 `cdt_js.exe`、`cdt_dbg.exe`、`cdt_cfg_shell.exe` PID；超时、取消或失败时终止本任务进程树并只清理本任务新产生的同组进程，避免误杀其他会话或既有服务，并等待 JtagServer 端口释放。任务快照的 `cleanup` 返回 `attempted`、`killed`、`portReleased`、`leaseReleased`，原始结果和日志继续保留。
- `pango_hw_scan/program/flash/execute/fla_list/fla_capture` 均支持可选 `cableFrequency`（15Mhz…100Khz）。默认频率扫链出现 `No devices detected` 时可改用 `1Mhz`；dbg 任务会先在 cfg 预热阶段执行 `cfg_set_cable_property` 再扫链。
- FLA 参数全部结构化：`buses`、`triggerUnits`、`triggerCondition`（`TU0 && TU1` / `TU0->TU1` 等受限表达式）、`storageCondition`、`captureType/samples/windows/position`、`waveNames`、`format`（`txt/ascii/vcd`）、`output`。MCP 只生成白名单内的 `dbg_fla_*` 脚本，不接受自由注入 Tcl。
- FLA 波形只能导出到工作区受控目录 `.xg-pango/fla/` 下（不得覆盖已有文件，扩展名须与 `format` 一致）；返回 `details.fla` 与 `hardware.fla`（含 `waveform.path/bytes/sha256`、总线 JSON 解析、`triggerSuccessful`（来自日志 `Core N trigger successful`）、`captureCommandSucceeded`、`exportCommandSucceeded`、真实日志）。FLA 不写 Flash、不生成/下载位流，但会改变调试核状态，工具标注为 `readOnlyHint=false`、`destructiveHint=true`。
- `dbg_fla_get_bus` 的输出是 JSON（`name` + `nets[{idx,name}]`），`hardware.fla.buses` 直接解析为结构化列表；`dbg_fla_set_trig_unit` 在 `cdt_dbg` 中必须带 `-unit`，不支持无参列举，触发单元信息取自 `.fic` 解析（`details.fla.fic.units[].triggerUnits`）。
- 真机验证（2026-12-29 PG2L100H，`temp/fla-acceptance` 计数器 FLA 位流）：`pango_hw_fla_list` 成功导入 FIC 并解析 `dbg_fla_get_bus` 返回的总线/通道；`pango_hw_fla_capture` 在 `triggerMode="immediate"` 下触发成功（日志含 `Core 0 trigger successful`），导出的 VCD 含 1024 个采样点与真实计数变化。`captureType="Nsamples"` 在部分调试核上会被 `cdt_dbg` 以 `Capture type or arguments is illegal` 拒绝，此时省略 `captureType` 使用调试核默认采样深度。条件触发模式会调用阻塞式 `dbg_fla_run`，需等待条件命中；脚本会生成 `-add`/`-select -set`/`-active` 触发条件命令。
- `jtag_dialog_watcher.ps1` 只确认 `cdt_dbg` 拥有且带 OK/确定 按钮的官方对话框（`JTAG Chain` 或包含 Tcl 错误文本），避免误点主窗口控件。
- 硬件任务目录为 `.xg-pango/hw-jobs/<jobId>`，脚本、工具日志与主日志均落在该目录，作为可审计证据。
- 综合可以无引脚约束运行；`gen_bit_stream` 要求适用于目标器件的完整 FDC 引脚、方向和电气/时序约束。缺失时 PDS 会报 `ConstraintEditor-0099` 等错误，MCP 将任务标为失败并返回日志，不会伪造比特流。
- `compilerDirectives` 会作为一个 Tcl 字符串传给 `compile -compiler_directives`，不解释或展开其中的命令。
- `pango_project_create` 的可选 `fic` 列表只接受工作区内的 `.fic` 文件（Fabric Debugger 调试核配置），写入 `project.json` 并在 `setup.tcl` 中生成 `add_fic`；`dev_map` 阶段 PDS 自动调用 Fabric Inserter 插核，`device_map/ins_rev/` 生成调试核源文件。`.fic` 中的信号名必须与综合后展平网表一致：层级实例内信号用 `inst/sig[bit]`，顶层信号被展平时可能带 `nt_` 前缀（例如 `nt_ad7606_busy`）；名字不匹配时 `dev_map` 报 `Inserter-0021` 并失败，不会静默忽略。
- 不读取或返回许可证内容；PDS 工具仍按本机 Pango 许可规则自行 checkout。

## 构建命令

管理工程首次构建会生成并执行：

```tcl
set_arch -family {Logos2} -device {PG2L100H} -speedgrade {-5} -package {FBG676}
add_design {<绝对源文件路径>}
add_constraint {<绝对约束路径>}
add_fic {<绝对 .fic 调试核路径>}
compile -top_module {<top>} -system_verilog
```

之后复用原生 `.pds`，通过以下入口做增量动作：

```text
pds_shell.exe -work_dir <project_dir> -project <project.pds> -run <action>
```

支持的 `action`：

```text
compile
synthesize
dev_map
pnr
place
route
route_optimize
report_timing
report_power
gen_netlist
gen_bit_stream
all
```

## 启动与配置

从本目录直接启动 MCP：

```powershell
python -I -B server.py `
  --workspace 'C:\work\my-pango-project' `
  --pds-root 'C:\Pango\PDS_2024.2\PDS_2024.2'
```

配置助手使用独立的 npm 依赖：

```powershell
npm install
node configure.mjs install `
  '<stellar.jsonc>' 'C:\work\my-pango-project' 'C:\Pango\PDS_2024.2\PDS_2024.2'

node configure.mjs enable '<stellar.jsonc>' 'C:\work\my-pango-project'
```

安装动作默认写入 `enabled: false`；显式 `enable` 后才启用。配置键为 `mcp.Pango`。已有用户定义或无关的 `Pango` 配置不会被替换。

`configure.mjs` 按以下顺序查找 Python：

1. `XG_PANGO_MCP_PYTHON`
2. `PYTHON`
3. `PATH` 中的 `python.exe`、`python3.exe`、`python` 或 `python3`

在 Xg-Stellar 等自带 Python 的环境中，可以将
`XG_PANGO_MCP_PYTHON` 指向随产品提供的解释器，无需修改本目录源码。

## 验证

单元和 stdio 协议测试：

```powershell
python -I -B -m unittest discover -s tests -p 'test_pango_mcp.py' -v

npm run test:configure
```

真实 PDS 集成测试会在临时工作区中通过 MCP 创建计数器工程并执行真实 `compile`、`synthesize`：

```powershell
python -I -B tests\integration_pds.py
```

PDS 首次构建需要少量架构初始化时间。自动化验收必须检查真实任务日志、退出码和生成的 `*_syn.vm` 等产物，不能只检查工具返回成功。

FLA 真机验收（需连接 PG2L100H；下载位流为破坏性操作，需显式授权环境变量）：

```powershell
$env:XG_PANGO_FLA_APPROVED='1'
python -I -B tests\integration_fla.py
```

默认使用 `--fic temp/fla-acceptance/fla_counter.fic`、`--bitstream temp/fla-acceptance/proj/generate_bitstream/top.sbit`、`--cable-frequency 1Mhz` 和 `--trigger-mode immediate`，依次执行下载、`pango_hw_fla_list`、`pango_hw_fla_capture`，并校验日志中的 `Core N trigger successful`、导出 VCD 的 SHA-256 与采样值变化；输出 `PASS_REAL_PANGO_FLA` 表示通过。若 FIC 与当前位流不匹配，`cdt_dbg` 会给出 `Debugger-4001: FIC file isn't matching`，watcher 会点掉警告对话框，任务返回真实日志与失败状态。

真实板卡硬件验收（只读扫链 + dbg 回读，需要连接 Pango 板卡与下载线缆）：

```powershell
python -I -B tests\integration_hw.py
```

输出 `PASS_REAL_PANGO_HW` 表示 `pango_hw_scan` 与 `pango_hw_execute`（dbg 后端）均在真实板卡通过。

SRAM 下载验收为破坏性操作，需显式授权环境变量（会在配置工作区生成最小无端口测试工程并覆盖板卡当前 SRAM 设计，断电后由 Flash 恢复）：

```powershell
$env:XG_PANGO_PROGRAM_APPROVED='1'
python -I -B tests\integration_program.py
```

输出 `PASS_REAL_PANGO_PROGRAM` 表示下载与校验在真实板卡通过。`pango_hw_flash` 的板卡验收需要用户提供 .sfc 并逐次授权，未授权时保持待验。

## 作者与许可

- 作者：玄戈星算（西安）科技有限公司
- 联系邮箱：contact@xgxs-tech.com
- 官网：https://www.xgxs-tech.com
- 版权：Copyright (c) 2026 玄戈星算（西安）科技有限公司
- 许可证：MIT License，SPDX 标识为 `MIT`

本目录中的自研源码使用 MIT License。紫光同创 Pango Design Suite、Fabric
Configuration、Fabric Debugger 及相关工具仍受其原始许可约束，不在本项目许可证授权范围内。
