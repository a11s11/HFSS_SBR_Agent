# HFSS SBR+ 自动化建模与调试指南

## 目录

1. 适用范围与结论边界
2. 总体架构
3. 配置、运行根与证据绑定
4. 从审计到验证的完整流程
5. 参数化旋转板的物理与几何约定
6. Optimetrics 批量扫参与缺失点补算
7. CPU、variation、DSO 与 MPI 的解释
8. NFD 复场、背景扣除与阵列综合
9. 完成判据与证据链
10. 历史问题调试索引
11. 交付清单

## 1. 适用范围与结论边界

本技能面向两个精确版本档：HFSS 2023.1 的历史离线兼容，以及 HFSS 2026.1
的离线准备、受控实时调用与证据化调试。核心对象是参数化旋转目标、有限地面、
近场线、Optimetrics 角度扫参、NFD/历史 CSV 复场和可恢复批处理。

### 1.1 精确版本档

| 档案 | 产品版本 | 当前边界 |
|---|---|---|
| `hfss-2023.1-legacy` | `2023.1` | 历史实机工件；当前环境未重新认证，仅离线命令 |
| `hfss-2026.1-live` | `2026.1` | 当前实时执行档；受身份、根目录和双授权门约束 |

配置使用 `hfss_sbr_agent/v2`。拒绝模糊版本、未验证版本和自动最近版本回退。
所有工程、载荷、NFD/CSV、DSO 与完成回执都必须绑定同一 profile。2023.1
详细经验见
[HFSS2023_1历史兼容与接口经验.md](HFSS2023_1历史兼容与接口经验.md)；
2026.1 实时宿主见
[HFSS2026_1接口与宿主边界.md](HFSS2026_1接口与宿主边界.md)。

先区分六个层级：

1. **合同层**：配置字段、路径关系、版本、哈希和回执结构正确。
2. **离线实现层**：Python 自检、单元测试和静态脚本检查通过。
3. **载荷层**：IronPython 建模载荷已生成并冻结接口结构，但尚未执行。
4. **宿主层**：固定 DesktopPlugin runner 已确认正确的 AEDT 实例和生命周期。
5. **求解层**：每个 variation 有可核验的分配、扫频、profile 和 NFD。
6. **物理层**：结果对网格、有限地面尺寸、边界、极化、采样和测量定义收敛。

不得用较低层级替代较高层级。特别是：

- `audit`、`preflight` 或不带 `--execute` 的 `build`、`pilot`、`run`
  返回成功，不等于 HFSS 已执行；实时状态也必须按证据范围解释。
- 生成的建模脚本符合冻结结构，不等于接口已经在当前安装上实机验证。
- NFD 文件存在，不等于频率、坐标、列映射和非零复场均正确。
- 单个有限地面结果，不等于无限地面或真实场景结论。

## 2. 总体架构

```text
用户请求
   │
   ├─ 普通 CPython：配置、哈希、静态审计、NFD、回执、对账
   │      │
   │      ├─ audit / preflight
   │      ├─ build -> IronPython 建模载荷（默认不执行）
   │      ├─ pilot / run -> 未提交的执行意图（默认）
   │      └─ resume 对账 / postprocess / validate
   │
   ├─ Windows 身份包装器：验证进程/listener 基本关系并记录身份字段
   │      └─ attached-pre -> 合同回执，不执行连接
   │
   ├─ AEDT IronPython
   │      ├─ 2023.1：历史 ScriptEnv/COM 建模载荷，仅离线生成
   │      └─ 2026.1：由固定 DesktopPlugin RunScript 执行，结束时 Release
   │
   └─ HFSS 2026.1 自带 CPython + 固定 DesktopPlugin
          ├─ 显式 --execute：build / pilot / run / resume / dso-*
          ├─ ScriptEnv.Connect -> 身份/对象读回 -> Release
          └─ 脚本级 profile/NFD 导出（不创建 formal completion）
```

仓库 CLI 默认停在“离线合同与意图”一侧，不启动桌面、不访问注册表，也不
提交求解。2023.1 档始终停在这一侧。只有 2026.1 档的 `build`、`pilot`、
`run`、`resume` 或三个 `dso-*` 命令
显式给出 `--execute` 并满足各自身份、载荷与授权条件时，才通过仓库内固定
HFSS 2026.1 DesktopPlugin 绑定连接已批准的 localhost 实例。该路径不接受
动态 adapter，也不控制 GUI。

## 3. 配置、运行根与证据绑定

### 3.1 隔离运行根

为每次实验建立独立 `run_root`，并满足：

- `run_root` 是 `workspace` 的严格子目录；
- 工程路径是 `run_root` 下的新 `.aedt` 文件；
- `model.project_name` 与 `.aedt` 文件 stem 完全一致，避免工程身份和
  路径身份在保存、附着或回执中分叉；
- NFD、回执和载荷目录都在 `run_root` 内；
- `preflight` 时工程不存在，运行根不存在或为空；
- 不使用旧运行根“续跑”新配置。

这样可以避免旧工程、旧 NFD 或同名回执污染新结论，也便于一次性打包证据。

### 3.2 语义绑定

回执绑定包含运行标识、工程名、工程路径哈希和配置语义哈希。语义哈希有意排除 `safety` 对象，因此授权开关的改变不会伪装成物理配置改变；但板尺寸、频率、近场定义等任一物理字段变化都会使旧回执失配。

不要手工复制旧回执到新运行根。恢复时重新验证：

- identity、live request 和 compile probe 等 transient 证据仍在各自短时窗口内；
- allocation、sweep、profile、NFD、导出回执等持久结果证据时间不在未来；
  这类持久证据不因年代较久而单独失效；
- 回执绑定与当前配置一致；
- 被引用文件存在且哈希一致；
- NFD 可按当前配置重新解析；
- variation 名称属于当前角度集合。
- NFD 引用元数据中的 variation、ScatteredFields、solution、analysis
  setup 和频率与当前完成点一致；
- 不同 variation 没有复用同一 NFD 规范化路径；若不同路径 SHA-256
  相同，则在 checkpoint 诊断组中解释物理对称性或异常复制。

### 3.3 source adapter

source adapter 负责项目特定的激励或源对象创建。通用技能不能安全猜测它，
因此必须：

1. 在隔离目录准备项目专用 `.py` 文件；
2. 保持模块顶层仅含可选 docstring 和一个同步函数
   `create_source(oDesktop,oProject,oDesign,parameters)`；
3. 使用普通 CPython 做严格 AST 检查；
4. 计算真实 SHA-256 并写入配置；
5. 保持模块名与文件名一致；
6. 在建模载荷执行前再次核对哈希。

adapter 禁止 import、helper、class、异步函数和其他顶层执行语句。函数体只允许
固定对象方法白名单：`oDesign.SetActiveEditor("3D Modeler")`、
`oDesign.GetModule("Solutions")`、editor 的 `InsertNativeComponent`、
Solutions 的 `EditSources`，以及冻结的纯 Python 容器与字符串操作。adapter
原始源码直接嵌入确定性 payload；live runner 由当前配置重新渲染，并要求
待执行字节与离线生成的 payload 完全相同。这样源逻辑、载荷哈希和实时执行
单元不会在 import 搜索路径或 helper 副作用下漂移。

公共 adapter 是脱敏、参数化的 SARR/FFD Custom Parametric Array 与
`ScatteredFields` 模板。失败关闭发生在示例 YAML 的占位输入路径和全零
SHA-256：使用者必须复制真实 FFD/SARR 输入、完成审计并更新哈希，才能通过
preflight；不得把公共占位配置直接提交给实时宿主。

### 3.4 本地证据与外发副本分层

正式运行需要两类用途完全不同的 JSON：

1. **本地可追溯回执**：schema 为 `hfss_sbr_agent/receipt/v1`，`artifact_scope` 为 `local_traceable`。它保存绝对路径、工程绑定和必要的宿主身份，以便验证文件、variation、进程和 NFD 是否属于同一运行。
2. **可分享副本**：schema 为 `hfss_sbr_agent/shareable_receipt/v1`，`artifact_scope` 为 `shareable_redacted`，并明确 `operational_evidence: false`。它删除用户名、PID、端口、会话、工程/设计名、adapter 标识和所有本地路径，仅保留安全哈希、物理参数摘要与判断结果。

二者不能互换。`validate`、checkpoint 和 `resume` 只消费本地证据；可分享副本不能恢复为本地证据。生成方法为：

```powershell
# 在命令产生结果时直接生成外发副本
python -B scripts/hfss_sbr.py validate --config <config> `
  --nfd <file.nfd> --shareable --receipt <public.json>

# 对已有的本地回执或 CLI JSON 做显式转换
python -B scripts/hfss_sbr.py redact-receipt `
  --input <local.json> --output <public.json>
```

带配置命令的本地 `--receipt` 只能写入 `exports.receipt_dir`。`attached-pre`
没有配置中的 receipt 根，其本地回执只能写在 identity evidence 所在目录；
写到其他目录必须加 `--shareable`。任一实时 `--execute` 都必须显式给出原始
`--receipt`，且禁止同次请求使用 `--shareable`。先让实时动作落盘本地证据，
再用 `redact-receipt` 生成不同 schema 的外发副本；端点端口以及任何
gRPC/本地端口都会被删除。离线命令仍可直接产生 shareable 副本。分享前应
打开最终 JSON，确认 `schema_version`、`artifact_scope` 和 `redaction`
三项正确。

## 4. 从审计到验证的完整流程

### 4.1 audit：只读合同审计

目标：尽早发现结构、版本和路径关系错误。

执行：

```powershell
python -B scripts/hfss_sbr.py audit --config <config>
```

检查结果：

- 配置 schema 与工具链合同；
- `workspace`、`run_root`、工程及导出目录关系；
- 当前文件系统中目录/工程是否存在；
- 回执绑定和配置哈希。

不要把 `audit` 当成 adapter 或 HFSS 可用性检查。

### 4.2 preflight：新运行与 adapter 门

目标：保证后续生成发生在干净边界内。

执行：

```powershell
python -B scripts/hfss_sbr.py preflight --config <config>
```

必须同时满足：

- workspace 已存在；
- 工程路径尚不存在；
- run root 不存在或为空；
- adapter 文件存在、后缀和模块名一致；
- adapter 的真实哈希与配置一致；
- adapter 通过严格静态检查。

失败时不要使用覆盖开关绕过；建立新运行根或修正 adapter。

### 4.3 build：默认生成，显式执行

目标：把经验证的配置编译为可审阅的 IronPython 建模载荷。

载荷结构包括：

- 在已由外部身份合同确认的 HFSS 2026.1 宿主中初始化脚本环境；
- 新建工程和 SBR+ 设计；
- 创建零厚度参数化旋转板；
- 在 `ground.enabled` 为 true 时创建有限地面；
- 调用哈希固定的 source adapter；
- 创建近场线；
- 插入 SBR+ 求解设置与 PTD/楔角参数；
- 插入 Optimetrics 角度扫参并保存场；
- 保存工程并释放脚本连接。

默认 `build` 不执行载荷。载荷路径必须位于配置的 payload 目录中，现有文件
不得覆盖。只有显式追加
`--execute --identity-evidence <identity.json> --receipt <live-build.json>`
时，CLI 才使用本次 `--output` 文件进入固定 DesktopPlugin。普通离线 build
不需要身份材料或外部 probe。实时执行中，`--output` 必须位于
`exports.payload_dir`，identity 与原始 live receipt 必须位于
`exports.receipt_dir`；越界文件即使存在且哈希正确也会在连接前被拒绝。

固定 runner 从当前 HFSS 2026.1 自带 CPython 反推唯一的
`AnsysEM/v261` 安装根，只从该根加载 `ScriptEnv.py` 和
`PyDesktopPlugin.py`，拒绝被工作目录或 `PYTHONPATH` 遮蔽的同名模块。
连接并读回 live identity 后，runner 调用同一安装自带的
`common/IronPython/ipy64.exe` 运行 compile-only probe v2。探针编译的不是
裸 payload 片段，而是包含已嵌入 source adapter 的完整确定性执行单元，并
绑定 payload、adapter、identity evidence 的 SHA-256、live Desktop PID、
版本和短时 UTC。它要求 `compiled/pass` 为 true 且错误字段为空，但不执行
code object，也不接受调用者提供、持久化或复用的 probe 文件。

探针通过后才调用 `desktop.RunScript(payload)`，并读回活动工程路径、工程名、
设计名、analysis setup 和 Optimetrics setup。成功状态
`model_built_and_read_back` 只证明建模调用返回及对象绑定匹配，不证明任何
求解或 formal completion。

生成时的路径检查不能消除生成后到执行前的竞态，因此载荷在 `NewProject`
之前还会用 IronPython/.NET 同时检查目标 `.aedt` 文件和对应
`.aedtresults` 目录；任一已存在就停止。随后 `SaveAs` 明确使用
`overwrite=False`，不会依赖先前检查静默覆盖工程。建模载荷不调用
`RestoreWindow`，不要求 GUI 获得焦点。

adapter 和载荷的 AST 检查采用失败关闭的可调用来源规则：禁用方法的“引用”与“调用”同样被拒绝；反射命名空间、动态 `getattr`、容器/调用返回值作为函数、未知名称别名和双下划线内省均不能通过。该检查是纵深防护而非 Python 沙箱，实时执行前仍须人工审阅并核对实际载荷哈希。

SARR/FFD 输入在离线生成和实时重渲染时都会按配置重新计算 SHA-256，因此
普通的文件误改、错误路径和配置漂移会被拒绝。不过，当前版本不会自动复制
体积可能较大的 SARR/FFD；从最后一次重哈希到 HFSS 读取之间仍以输入目录
没有不受信任的并发写入者为前提。对更高威胁模型，应先把两份输入复制到
当前 `run_root` 内独占、只读的受控目录，确认复制前后与副本哈希一致，再
把副本路径写入配置。报告中应把默认能力称为“输入完整性与漂移检查”，而
不是“并发抗篡改快照”。

静态检查同时使用保守的 IronPython 2.7 语法子集，拒绝 f-string、
async/await、注解、Python 3 参数形式和其他已知不兼容节点。它仍由普通
CPython 解析，不能代替目标宿主编译。实时 build 的固定 runner 在 live
identity 读回后自动完成上述同安装 probe v2，并把结果绑定进本次 live
request/receipt；probe 失败或绑定漂移时停止。发布离线测试只能验证探针和
消费门合同，不能写成本机已经完成实时建模。

### 4.4 attached-pre：先识别宿主

实时固定 runner 只能连接已经被明确批准的 AEDT 实例。当前 Windows
包装器直接验证：

- 进程名属于批准的 AEDT 名称；
- 可执行文件版本为 HFSS 2026.1；
- 给定进程拥有给定的 loopback listener；
- 进程的 Windows session 与调用者传入的 session 参数一致。

包装器会读取并记录 owner 和进程创建时间，也会回显调用者传入的 desktop configuration；它不会把 owner 与当前用户比较，不会把传入 session 与当前 PowerShell 会话比较，也不会把创建时间或 configuration 与预先批准的基线比较。外部审批层必须另行完成这些比较后，才可把实例视为“已批准目标”。

`attached-pre` 的默认 stdout 是本地证据，含 identity evidence 绝对路径、用户名、PID、端口、session、进程创建时间和 desktop configuration。该命令没有 `exports.receipt_dir` 配置边界，因此把 identity evidence 的父目录作为独立的本地回执根，拒绝向该目录之外写入 operational receipt；需要提供诊断附件时使用 `--shareable --receipt <public.json>`，输出会保留 identity evidence 的 SHA-256，但删除上述本地身份值。

`attached-pre` 仅校验材料的字段与 60 秒短时新鲜度，不查看活动进程，也不
执行连接。连接由 HFSS 自带 CPython 中的固定 DesktopPlugin runner 完成。
endpoint 只是插件 localhost listener，不是 Native gRPC 端口，也没有可替代
身份绑定的 gRPC 发现步骤。结束时只释放脚本上下文，不关闭用户桌面。

Windows 包装器默认把 identity evidence 放在临时目录，并在校验结束后删除。
实时 `--execute` 需要后续读取原始材料时，调用者必须显式给出
`-PersistIdentityEvidencePath <absolute.json>`。该路径只允许盘符或 UNC
绝对路径，父目录必须已存在，目标文件必须不存在；包装器在同一目标目录生成
临时副本后原子移动，并在任何碰撞时拒绝覆盖。持久文件包含用户、PID、端口、
session、进程创建时间和 desktop configuration，属于敏感本地证据。
若该文件随后用于任一实时 `--execute`，持久化目标还必须位于配置的
`exports.receipt_dir` 内；包装器允许的任意绝对路径并不自动成为实时运行的
受控证据根。
持久化不表示审批通过，也不能把该文件直接外发。

### 4.5 DSO：先审计，后事务

先用 `dso-audit` 对配置绑定的 ACF 做路径与哈希审计。配置中的
`target_acf` 和 `rollback_acf` 必须各有绝对路径和 SHA-256，且路径、哈希
均不同。`configure` 使用前者作为目标、后者作为失败回滚；`restore` 反向
使用。CLI 传入的路径和当前文件哈希必须与对应角色完全匹配。

无 `--execute` 时，`dso-configure` 和 `dso-restore` 仍只输出
`not_submitted` 意图。实时事务还要求用户明确授权、配置门与命令门同时
开启、新鲜 DesktopPlugin 身份、`exports.receipt_dir` 内未被占用的原始
回执，以及显式 `--rollback-acf`。其固定流程是：

1. 在任何 Desktop 连接前复核配置合同、两个 CLI 路径和当前 SHA-256；
2. 把目标和回滚文件分别流式复制到
   `exports.receipt_dir/dso_snapshots`，用 `O_EXCL` 创建，比较源复制前后、
   流式摘要和副本摘要，再将副本封为只读；
3. 连接固定 HFSS 2026.1 DesktopPlugin，读回版本、PID、端口和 desktop
   configuration，任一漂移都在注册表动作前停止；
4. 用
   `GetRegistryString('Desktop/ActiveDSOConfigurations/HFSS')`
   取得事务前活动配置名；
5. 立即重算目标副本哈希，只把该副本交给 `SetRegistryFromFile`，调用后再次
   重算副本哈希；
6. 用 `SetRegistryString` 切换到合同中的目标活动配置名，再以同一 key 精确
   读回；
7. 任一步失败时，对显式回滚副本执行相同的调用前后哈希门，恢复事务前活动
   配置名并精确读回；回滚自身失败必须单独记录，不能写成成功；
8. 附着 GUI 只执行一次 `ScriptEnv.Release()`，不关闭用户 Desktop。

`dso-audit --execute` 使用相同身份边界，但只读活动配置名，不调用
`SetRegistryFromFile` 或 `SetRegistryString`。production 绑定固定且仅包含
上述三个 Desktop API，不接受动态 adapter，也不直接改写复杂配置字符串。

这里要特别区分“输入 ACF 完整文件”“受控副本”和“HFSS 导入后的 active ACF
内容”。脚本能校验前两者，并能记录 vendor 返回值及活动配置名精确读回；
当前接口合同不能导出或读回第三者。因此回执必须明确：

- `content_readback_supported=false`；
- `after_acf_hash_read_back=false`；
- 输入/副本哈希不是导入后完整 ACF 内容哈希；
- 回滚的 `verified` 仅覆盖回滚输入完整性、vendor 调用和活动名读回，不代表
  读回了 HFSS 内部完整 ACF。

仓库中的 `FakeDesktop` 测试覆盖授权前不连接、身份漂移、成功事务、目标读回
失败后的回滚、回滚失败、`O_EXCL` 碰撞、源哈希漂移和 vendor 调用期间副本
篡改。这些都是离线控制逻辑与防护验证；本次发布整理不连接 HFSS，也不修改
本机 DSO。

### 4.6 pilot：最小正向闭环

配置与命令双门通过后，默认 `pilot` 只生成第一个 variation 的执行意图。
显式追加
`--execute --identity-evidence <identity.json> --payload <payload.py>
--receipt <live-pilot.json>`
后，固定 DesktopPlugin 才把目标变量设为首点、严格读回 nominal variation，
并调用 `Design.Analyze(analysis_setup)`。身份和 payload 只允许在
`--execute` 时出现；identity 必须位于 `exports.receipt_dir`，payload 必须
位于 `exports.payload_dir`。

实时返回 `solver_call_returned_evidence_pending` 只表示阻塞调用返回，
`completion_claimed` 和 `formal_completion_created` 仍为 false。此后应验证：

- 工程保存成功；
- Optimetrics 设置名存在；
- sweep evidence 为 `submission_mode: single_variation`，恰好一个点，且
  `blocking_call.method: Design.Analyze`；
- 有合法资源分配；
- 离散扫频结果存在；
- 该 variation 的 profile 完整；
- NFD 有正文、频率正确、坐标正确且复场非零。

pilot 未闭环前，不扩大到全角度批处理。

### 4.7 run：默认生成意图，显式提交批处理

默认 `run` 生成所有期望 variation 的未提交清单。显式追加
`--execute --identity-evidence <identity.json> --payload <payload.py>
--receipt <live-run.json>`
后，固定 DesktopPlugin 才调用一次
`Optimetrics.SolveSetup(optimetrics_setup)`。求解双门不因
`--execute` 而放宽；identity/payload 仍须分别位于 receipt/payload 受控根。
实时返回仍是
`solver_call_returned_evidence_pending`，不等于批处理完成。

后续证据必须：

- 按配置计算角度集合，不从历史目录猜测；
- sweep evidence 为 `submission_mode: optimetrics_batch`，且
  `blocking_call.method: Optimetrics.SolveSetup`；
- 保存每个 variation 的稳定标识；
- 每完成一个点立即落盘 profile、NFD、分配与回执；
- 允许批次中断后按证据补缺，不依赖内存状态；
- 不因某个点缺少通用“normal completion”文本而直接判失败。

### 4.8 resume：默认对账，显式逐点补算

checkpoint 只保存结果工件回执路径与哈希。`resume` 不接受任何自报结果列表，
逐份验证保留名称为 `variation_completion` 的结果工件回执。该 kind 名称不
表示 solver 已完成。

一个 variation 只有同时具备以下五段独立证据，才能进入
`result_present_variations`：

- 批分配 JSON 严格解析、绑定和哈希一致；
- 批扫频 JSON 严格解析、绑定和哈希一致；
- 单点 profile JSON 严格解析、绑定和哈希一致；
- NFD 存在、哈希一致且重新解析通过；
- 原始 parent `live_execution` 与独立 `live_profile_nfd_export` 回执均绑定
  当前 variation，且导出回执状态为 `validated_result_artifact`。

此状态只表示“结果工件存在且通过当前验证”，固定
`completion_scope: validated_export_artifact_only`、
`solver_completion_attested: false`，不得写成 solver/formal completion。
持久结果证据只拒绝未来时间或与相关结束时间矛盾，不因年代较久而自动失效。

默认 `resume` 输出“结果存在/缺失”对账，不启动补算。只有显式
`--execute --allow-solve --identity-evidence <identity.json>
--payload <payload.py> --receipt <live-resume.json>`
并通过配置求解门时，固定 DesktopPlugin 才对经证据确认的每个 missing
variation 逐点调用 `Design.Analyze`。每个点的 sweep evidence 都必须使用
`single_variation`，不能把多次 Analyze 包装成一次 Optimetrics 批回执。
identity/payload 同样必须分别位于 receipt/payload 受控根。

为防止旧运行或外部文件混入，checkpoint、completion、allocation、sweep
和 profile 的规范路径都必须位于 `exports.receipt_dir`，NFD 必须位于
`exports.nfd_dir`；即使哈希正确，路径越界的文件仍会被拒绝。

每次 `resume --execute` 都必须在同一 live connection 上先调用
`oDesktop.AreThereSimulationsRunning`。只接受合法 idle；busy、异常或非
布尔/0/1 返回都拒绝补算，不接受调用者提供的空闲状态文件。

若用户中止实时控制器，状态固定为
`user_interrupted_solver_state_unknown`，CLI 返回 130，并记录
`solver_state_confirmed_stopped: false`、`resume_allowed: false`。这不证明
HFSS/Savant 已停止；后续必须重新执行 live idle audit，期间禁止补算、重复
resume 或杀进程。

### 4.9 postprocess：复场处理

CLI 保留 JSON 复向量兼容入口：

```powershell
python -B scripts/hfss_sbr.py postprocess --config <config> `
  --measured <json> --background <json> [--weights <json>]
```

也可直接消费两份 NFD：

```powershell
python -B scripts/hfss_sbr.py postprocess --config <config> `
  --measured-nfd <target.nfd> --background-nfd <background.nfd> `
  --component Ez [--weights <json>]
```

两种输入模式严格互斥。JSON measured/background 必须成对且不能指定
component；NFD 模式要求两个路径和 component 三者齐全，component 必须存在于
`near_field.component_columns`。NFD loader 会先分别完成频率、行列、有序
坐标、有限性和必需非零分量审计，再要求两份文件的坐标逐点相同。通过后只对
选定分量进行复数背景扣除。脚本级 `process_nfd_pair(...)` 允许显式传入
`combiner`，但 CLI 不接受动态代码。

对测量/仿真复场先按相同采样和分量做背景扣除：

\[
\mathbf{E}_{\mathrm{net}}=\mathbf{E}_{\mathrm{measured}}-\mathbf{E}_{\mathrm{background}}.
\]

若省略 `--weights`，当前实现使用与净场等长的全 1 复权，并继续执行求和，而不是只返回背景扣除结果。若权向量为 \(\mathbf{u}\)，默认综合为：

\[
y=\mathbf{u}^{H}\mathbf{E}_{\mathrm{net}}
  =\sum_n u_n^{*}E_{\mathrm{net},n}.
\]

这是共轭内积，适用于复权阵列综合。只有模型定义明确要求非共轭转置时，才使用：

\[
y=\mathbf{u}^{T}\mathbf{E}_{\mathrm{net}}.
\]

不要只比较幅度后再扣背景；复数相位信息必须保留。执行前检查：

- measured 与 background 维度一致；
- 权向量长度与采样/通道维度一致；
- 实部、虚部均为有限数；
- 坐标、频率、分量顺序一致；
- 单位和归一化定义一致。

JSON 回执使用 `input_mode: json_complex_vectors`；NFD 回执使用
`input_mode: validated_nfd_component`，并保留 component、coordinates 和
两份 NFD audit。共同字段包括 `background_subtracted`、`synthesized` 与
`synthesis`。这些字段只证明指定数学处理已执行，不扩展求解完成语义。

### 4.10 validate：离线证据验收

`validate` 可组合检查：

- 配置及 adapter；
- 输入回执的时间和绑定，并记录当前文件哈希；transient 回执执行短时新鲜度
  门，持久结果回执只拒绝未来时间；普通 `--input-receipt` 不与外部期望哈希
  比对；
- NFD 的表头频率、行列数、坐标线、分量映射和非零性；
- 普通脚本的严格安全模式；
- 生成载荷的 `model_payload` 模式。

静态模式只证明脚本没有触发被禁止的调用结构，不能取代实时接口验证。

### 4.11 脚本级 profile/NFD 导出

实时导出由
`scripts/hfss_sbr_nfd_export.py::export_profile_and_nfd(...)` 提供。它不是
第 16 个 CLI 命令，不负责附着、启动求解或创建 formal completion。调用方
必须提供仍有效且已验证的 live connection、当前配置、requested variation、
profile/NFD/export-receipt 三个互异的受控输出路径，以及下列强制合同：

1. 原始 `parent_live_execution`：位于 `exports.receipt_dir`，schema 为
   `hfss_sbr_agent/live_execution/v1`，状态为
   `solver_call_returned_evidence_pending`，且含当前 variation 对应调用和
   干净 release 证据；
2. `source_contract`：包含配置语义哈希、显式
   `ScatteredFields` `EditSources` payload 及其 SHA-256；两者必须与配置
   `model.source_adapter.parameters.scattered_field_source_contract`
   冻结的 payload/sha256 完全相同，不能由调用方另造一份自签名激励；
3. `identity_binding`：绑定 localhost DesktopPlugin、2026.1、
   PID/端口、工程绝对路径、工程名和设计名；
4. `profile_auditor`：实际解析临时 profile 并返回自身 schema 与完全匹配的
   SHA-256；省略或返回无效结果时失败关闭。

函数从 live connection 重新读回 Desktop、工程、设计与 setup；仅传入脱离
连接上下文的 design 对象不足以授权导出。endpoint 是 DesktopPlugin listener，
不是 gRPC 端口。parent、source、identity、live readback 任一失配都会在场
导出前失败。

接口不调用或虚构未经实机验证的 `GetAllSource*` 方法。源的名称、幅度和相位
必须来自显式、哈希绑定的 `source_contract`，随后才传给
`Solutions.EditSources`。NFD solution 固定为
`<sbr.setup_name> : Sweep`；`ScatteredFields` 是场类型，不能拼接成
solution 名。

profile 和 NFD 都先导出到同目录临时文件，分别通过强制 auditor 与 NFD
解析门后再提交；三个最终路径会先以同一事务 token 和 requested variation
执行 `O_EXCL` 非覆盖预留，提交前再次核对预留所有权，任一失败只清理仍能
证明属于本次事务的文件。成功后单独写出
`hfss_sbr_agent/live_profile_nfd_export/v1` export receipt。返回对象固定
`status: validated_result_artifact`、
`completion_scope: validated_export_artifact_only`、
`solver_completion_attested: false` 和
`formal_completion_created: false`，profile claim 也只到
`raw_profile_integrity_only`。allocation、带 `submission_mode` 的 sweep 和
variation 级结果工件回执仍须在外层独立闭合。

外层验证不会只相信 export receipt 自报的 requested variation。它还会把
`design_variation_key` 与 `available_variations_snapshot` 重新按配置变量
解析，要求目标角度只有一个等价解键，并核对
`intrinsic_variation_key` 与配置近场频率的固定格式完全一致。

## 5. 参数化旋转板的物理与几何约定

### 5.1 零厚度板

当前合同要求 `plate.thickness` 数值严格为零，板应建成 sheet，而不是近似薄实体。当前生成载荷把目标板固定为有限 PEC sheet，并分配 `Perfect E` 且 `InfGroundPlane=false`；YAML 中没有可改变材料的字段。若研究对象不是 PEC，必须修改并重新审计外部建模适配层与合同，不能只改 YAML。

避免用一个极小但非零厚度“骗过”合同，因为这会引入：

- 额外侧壁和边缘；
- 体网格或材料路径变化；
- 与 PTD 边缘定义不一致；
- 参数旋转后几何拓扑变化。

### 5.2 坐标与旋转

板由宽度、高度、中心和旋转轴定义。当前合同固定绕全局 Z 轴旋转，角变量由 `target.angle_variable` 命名。

推荐的几何表达是：

\[
\mathbf{r}(\alpha)=\mathbf{c}+\mathbf{R}_z(\alpha)
  \bigl(\mathbf{r}_0-\mathbf{c}\bigr),
\]

其中 \(\mathbf{c}\) 为旋转中心，\(\mathbf{R}_z\) 为绕 Z 轴的旋转矩阵。确保：

- 旋转中心与物理转台轴一致；
- 板的局部宽/高方向在零角状态下定义清楚；
- 源、近场线和有限地面不随目标误旋转；
- Optimetrics 改变同一个角变量；
- 角度正方向在报告中明确。

### 5.3 SBR+ 关键设置

配置显式固定：

- 求解类型为 SBR+；
- 频率、每波长射线密度和最大反弹数；
- PTD 设置精确为 `PTD Correction`，并记录边缘密度和是否包含 sheet edges；
- 最大楔角；
- 源过滤中心和半径。

这些字段共同决定射线采样、传播和边缘绕射。不能只记录频率而省略 PTD、边缘和反弹设置。

### 5.4 有限地面

当前生成载荷在 `ground.enabled` 为 true 时，以
`ground.center: [x,y,z]` 配合 width/height 推导矩形起点，创建有限 PEC
sheet，并分配 `Perfect E` 且 `InfGroundPlane=false`。地面位置只由 center
描述，不另设竖直标量。SBR+ 及 SBR+ Hybrid Region 不支持无限大地面。
需要“近似无限地面”时可采用三条路线：

1. **有限地面收敛**：逐步增大地面尺寸，保持其余条件不变，比较目标指标和边缘敏感性；
2. **阻抗面近似**：在模型适用时用已验证的表面阻抗或等效边界，清楚说明频率、极化和入射角适用范围；
3. **切换求解器**：若无限周期、分层介质或严格无限边界是核心物理要求，评估更合适的 HFSS 求解类型或其他方法。

不要把有限板结果直接命名为无限地面结果。

## 6. Optimetrics 批量扫参与缺失点补算

### 6.1 variation 集合

当前实现要求 `(stop-start)/step` 在浮点容差内为整数，并在配置阶段拒绝
非整除区间。普通十进制舍入如 `0:0.1:0.3` 能通过；真正非整除的
`0:0.1:0.31` 不能进入建模或求解意图。生成 variation 时，最后一点直接
规范化为配置的 `stop`，因此期望集合不会越过终点。批处理前仍应打印实际
期望集合，并检查：

- step 为正；
- stop 不小于 start；
- variable 与目标角变量完全一致；
- `save_fields` 为 true；
- variation 数量在合理上限内。

不要从已有目录名反推集合，因为旧目录可能缺点、重复或属于其他配置。

### 6.2 提交入口

提交入口按 `submission_mode` 严格固定：

- `optimetrics_batch`：只对应一次 `Optimetrics.SolveSetup`，用于
  `run --execute` 的整批 Optimetrics；
- `single_variation`：只对应 `Design.Analyze`，而且期望集合与点数必须恰好
  为一个，用于 pilot 或 resume 的单点。

不要把设计级 `Analyze` 与 Optimetrics setup 的批处理入口混用，也不要把多次
单点 Analyze 汇总后伪装成一次 `optimetrics_batch`。

实机适配器应在提交前读回：

- setup 名称；
- setup 类型；
- 变量范围；
- 是否保存场；
- 关联的 SBR 设置。

### 6.3 normal-completion 的正确使用

不同运行模式下，批级日志可能有分配和扫频完成，但不会为每个 variation 产生相同的通用“normal completion”文本。因此：

- 批级：验证阻塞调用返回、合法资源分配、预期离散 sweep 数、无崩溃/无用户取消；
- 点级：验证该 variation 的 profile、NFD 和绑定回执；
- 不把缺少某一句日志文本当成唯一失败条件；
- 也不因进程退出码为零就跳过 traceback 和结果证据检查。

这里的“验证”不是检查某个日志文件是否非空，也不是读取执行器写入的
`complete: true`。本技能要求三类可重算的版本化 JSON：

1. `batch_allocation_evidence/v1`：记录本批 setup、总核预算、每点开始/结束
   UTC、分配核数和 MPI rank；离线验证器重算所有时间重叠处的核数和；
2. `batch_sweep_evidence/v1`：记录 `submission_mode`、期望 variation 集合、
   完成 variation 集合、点数、期望频率及与模式严格对应的
   `Optimetrics.SolveSetup` 或 `Design.Analyze` 阻塞调用开始、返回和返回码；
3. `variation_profile_evidence/v1`：记录一个点的时间、频率、资源、
   完成事件和并行模式，并与前两类证据逐项对账。

三类 schema 都采用精确字段集合，并绑定当前配置的语义哈希和 Optimetrics
setup。普通文本、未知字段、错误类型、错频率、错 variation、超额并发、
MPI 超过分配核数、未解释的串行回退、crash、用户取消、traceback 或 fatal
都不能构成完成证据。`diagnostics` 只用于已经分类的非错误说明；token
检查刻意保守，不要把含有异常关键词的无关说明写入该字段。

动作与证据模式还要再做一次跨回执绑定：`run` 必须对应配置完整有序点集的
`optimetrics_batch`；`pilot` 只能对应首点 `single_variation`；`resume`
每个结果只能对应该 missing 点的 `single_variation`。配置内子集、正确方法
配错误动作、或正确动作配错误点集都不能生成有效结果工件。

完整字段和四任务示例见
[配置合同与命令接口.md](配置合同与命令接口.md)、
[batch_allocation.example.json](batch_allocation.example.json)、
[batch_sweep.example.json](batch_sweep.example.json) 和
[variation_profile.example.json](variation_profile.example.json)。

### 6.4 缺失点补算

补算流程：

1. 冻结原配置和语义哈希；
2. 加载 checkpoint 中的回执路径与哈希；
3. 用 `resume` 重新解析所有完成证据；
4. 生成严格的 missing variation 集合；
5. 若此前控制器超时，先重新建立实时连接并执行宿主 idle audit；超时本身不
   证明 solver 停止；
6. 仅在显式授权且实时审计返回合法 idle 后，用 `resume --execute` 提交经确认
   的 missing 集合；不杀进程、不与未结束原批次重叠补算；
7. 每个新结果点生成独立的 `validated_result_artifact` 结果工件回执；
8. 再次对账直至 missing 为空。

任何补算失败都应先写 checkpoint，再抛出异常或退出，避免丢失已完成点。
checkpoint 不接受自报结果列表；真正的结果存在状态来自其引用且哈希匹配的
JSON/NFD/parent/export 证据。旧式
`complete: true`、`valid: true` 和任意非空 profile 文本会被拒绝。

每个 completion 的 NFD 引用还必须声明同名 variation、
`field_type: ScatteredFields`、导出 solution、匹配的 SBR analysis setup
和频率。checkpoint 会建立“规范化 NFD 路径 → variation”映射；任意跨
variation 路径复用都会整体拒绝，不能用同一场文件伪装成两个已完成角度。
它也会按 SHA-256 聚合内容相同的不同路径，但只生成
`duplicate_nfd_content_groups` 诊断，不降低完成状态。原因是旋转平板的
0°/180° 等对称角可能经过独立导出后仍得到字节完全相同的 NFD。诊断组
必须保留 variation 和不同路径，后续结合几何对称性解释；若并非预期对称
工况，则应人工排查复制、导出上下文或缓存污染。

## 7. CPU、variation、DSO 与 MPI 的解释

### 7.1 三种数量不要混淆

- **总 CPU 预算**：用户/调度器允许本次作业使用的核数；
- **单 variation 分配**：某个求解点实际获得的核数；
- **同时 variation 数**：时间上真正重叠执行的点数。

“GUI 显示多个 engine”不自动证明 variation 并发；也不能用总核数去强制每个 variation 的 profile 都显示相同核数。

### 7.2 manual engine 模式

在手工 engine 分配下，总预算可能被拆分为多个任务。合法性应依据：

- 每个任务的分配为正且不超策略；
- 并发任务分配之和不超总预算；
- profile 中的分配与批分配记录相容；
- variation 的时间区间是否真实重叠。

不要用“每个点必须等于总核数”的正向控制，否则会把合法 manual 模式误判为失败。

例如，总预算 8 核、四个 variation 同时运行、每点 2 核且 2 个 MPI rank
是合法的 manual4 拆分；重叠峰值为 `2+2+2+2=8`。若每点改为 3 核，则
重叠峰值为 12，必须判为超配。验证器使用半开时间区间重算该峰值，而不
相信 GUI 中显示的 engine 数或 evidence 中单独声明的峰值。

### 7.3 DSO 与 variation 并发

DSO 配置决定可用引擎和调度策略，但是否产生 variation 并发要看实际提交类型和调度结果。证据优先级：

1. 每个 variation 的开始/结束时间；
2. 批分配文件；
3. 每个 profile 的资源记录；
4. MPI 进程信息；
5. GUI 摘要，仅作辅助。

即使一次实机导入、活动名切换和活动名读回均成功，也只能证明该次事务在既定
有界范围内执行，不能补足完整 active ACF 内容读回。production adapter 的
代码可用性、某次本机事务回执和求解时实际并行效果是三个独立结论；本次仅做
离线发布验收，不能据此声称本机 DSO 已修改或恢复。

### 7.4 MPI

MPI 证据用于解释一个 variation 内部的并行求解，不等同于 Optimetrics 同时运行多个 variation。检查 MPI 时确认：

- MPI 数与适配器期望一致；
- profile 与分配日志一致；
- 没有静默回退到串行；
- 没有因 oversubscription 导致总预算超限。

GPU 数同样只能按实际求解器支持和 profile 证据解释，不能硬编码“必须使用 GPU”。

结构化 profile 还要求 `mpi_ranks <= allocated_cores`。若多核分配只出现
一个 rank，执行器必须标记 `serial_fallback` 并写入具体原因；`unknown`、
`none`、`n/a` 或空值不能解释静默回退。被解释的回退只说明证据可对账，
不等于性能达到预期，仍应在报告中单列。

## 8. NFD 复场、背景扣除与阵列综合

### 8.1 文件验收

一个可接受的 NFD 至少满足：

- 表头频率与配置期望在容差内；
- 数据行数等于近场点数；
- 每行列数一致且严格等于期望列数；
- 三个坐标列互不重复；
- 各复分量的实部/虚部列不重叠；
- 采样点位于配置定义的直线上；
- 要求的场分量存在非零有限值；
- 文件哈希与回执一致。

只有表头、空正文或全零场都不是完成证据。

### 8.2 线采样

对起点 \(\mathbf{r}_0\)、终点 \(\mathbf{r}_1\) 和 \(N\) 个点，第 \(i\) 个期望坐标为：

\[
\mathbf{r}_i=\mathbf{r}_0+
\frac{i}{N-1}(\mathbf{r}_1-\mathbf{r}_0),\quad i=0,\ldots,N-1.
\]

使用 `coordinate_tolerance` 比较实际坐标。若坐标方向反向、点数错一或列映射错误，应判失败，不要排序后悄悄接受。

### 8.3 复数列映射

每个分量由 `[real_column, imag_column]` 定义。解析后：

\[
E_k=E_{k,\mathrm{re}}+jE_{k,\mathrm{im}}.
\]

本技能针对 HFSS 2026.1 的真实 16 列 NFD 使用零基索引：坐标
`[1,2,3]`，`Ex=[4,5]`、`Ey=[6,7]`、`Ez=[8,9]`。索引 0 及剩余列不属于
上述坐标或三分量实虚部。映射写入配置并纳入语义哈希；不要沿用合成夹具或
旧导出模板的列号。

## 9. 完成判据与证据链

推荐证据链：

```text
config
  ├─ config SHA-256 / semantic binding
  ├─ source adapter SHA-256
  ├─ build payload SHA-256
  ├─ attached identity evidence（若有显式实时执行）
  ├─ parent live_execution（原始本地回执）
  ├─ DSO before/desired/after 摘要（若有批准变更）
  ├─ batch allocation + discrete sweep
  └─ validated_result_artifact × N
        ├─ profile SHA-256
        ├─ NFD SHA-256 + 重新解析审计
        └─ live_profile_nfd_export SHA-256
```

为每个 variation 单独形成闭环，才能在中断后只补缺失点。交付时同时保存：

- 原始配置；
- 实际 adapter；
- 生成载荷和回执；
- 固定 live runner 版本、live request 与回执摘要；
- 批分配与 sweep 证据；
- profile、NFD 和完成回执；
- checkpoint 与最终 validate 回执；
- 后处理输入、输出和公式约定。

### 9.1 跨版本工程与证据

工程从 2023.1 被 2026.1 打开并保存后可能不可逆升级。正确做法是：

1. 对历史工程、source adapter 和依赖建立只读输入快照；
2. 记录输入哈希和原 profile；
3. 在新的 2026.1 运行根打开副本；
4. 把升级后工程、读回和结果全部标为 2026.1；
5. 不用升级后的对象反向证明 2023.1 接口；
6. 不跨 profile 复用完成回执、NFD、CSV、DSO 或宿主身份。

v1 配置只能通过 `migrate-config` 非覆盖映射为
`hfss-2026.1-live`/`2026.1`。2023.1 配置必须明确创建为 v2 历史档，不能
借迁移命令猜测。

## 10. 历史问题调试索引

下表用于快速定位；完整回归要求见 [故障模式与回归防护.md](故障模式与回归防护.md)。

| # | 现象 | 根因 | 调试与修复 | 防复发 |
|---:|---|---|---|---|
| 1 | Windows 文件搜索漏项 | 反斜杠/正则转义错误 | 改用字面路径与 `rg --files` | 加含空格和反斜杠 fixture |
| 2 | IronPython 载荷被 `py_compile` 或 marshal 信息误判 | 混用 CPython、DesktopPlugin 与 IronPython 的语法/对象边界 | 分宿主检查；marshal 提示不能单独证明求解失败 | AST、冻结合同与目标宿主 compile-only 探针 |
| 3 | 退出码为零但日志有 traceback | 包装器只看进程码 | 同查 stdout/stderr 和回执 | 回归 exit-zero-plus-traceback |
| 4 | 新任务读到旧结果 | 复用同叶目录或旧运行根 | 新建隔离根并校验为空 | preflight 路径门 |
| 5 | 工程被字节级补丁破坏 | 把 AEDT 当普通文本/二进制补丁 | 只用官方保存接口 | 禁止原地修补工程 |
| 6 | 欢迎弹窗阻塞自动化 | 首次启动未完成 | 人工完成一次初始化 | pilot 前 GUI 就绪检查 |
| 7 | 插入设计失败 | 插件尚未预热 | 等待宿主完全就绪后重试一次 | 附着健康探针 |
| 8 | 连接失败或连错宿主 | 混用 Native gRPC 与 DesktopPlugin | 固定传输和身份合同 | 传输类型回归 |
| 9 | 出现重复桌面 | 延迟窗口被误判未启动 | 先查实例身份再决定 | 禁止盲目二次启动 |
| 10 | 连接到旧实例 | 本地监听器复用，或审批层未比对 owner、当前会话、创建时间和 configuration | 由外部审批层核对包装器记录值与预期目标 | 短时身份材料加独立审批比对 |
| 11 | 插件脚本提前退出 | `sys.exit` 绕过宿主清理 | 用返回值/受控异常 | 静态禁用危险退出 |
| 12 | 控制器超时后桌面崩溃或重复补算 | 把等待超时误当成 solver 已停止，随后强杀客户端或启动补算 | 保留调用证据，独立确认宿主/进程已空闲 | 超时策略字段加 controller-timeout diagnostics 回归 |
| 13 | 用户桌面被关闭 | 附着脚本调用 Shutdown/Quit | 只调用 `Release()` | 生命周期静态门 |
| 14 | 保存/关闭冲突 | 复用已打开同名工程且所有权不清 | 新工程名和新路径 | preflight 工程不存在 |
| 15 | 找不到 Optimetrics 设置 | setup 类型 token 猜错 | 读回真实类型和名称 | 冻结接口结构 |
| 16 | 求解入口与提交模式不匹配 | 未区分整批 Optimetrics 与单点设计求解 | batch 用 `SolveSetup`；single 用单点 `Analyze` | mode/method/point-count 回归 |
| 17 | NFD 选错解 | 派生解标签与 base sweep 映射错误 | 显式读回可用 solution | NFD 频率/解名回归 |
| 18 | 空 NFD 被判完成 | 只检查文件存在 | 校验正文、行列、坐标、非零场 | NFD 解析门 |
| 19 | 导出失败 | 路径过长 | 缩短 workspace/run 标识 | 最大路径配置门 |
| 20 | 时间戳或证据时效误判 | 七位小数不兼容，或把短时门用于持久结果 | 统一 UTC 格式；仅 transient 做短时门 | 未来/旧持久证据回归 |
| 21 | 无事件被误判为错误 | 事件查询无匹配返回非预期状态 | 把“无匹配”分类为空证据 | 单独回归无事件 |
| 22 | `typeperf` 性能日志无法解析 | 重定向、区域和代码页导致 UTF-8/UTF-16/本地编码变化 | 保留原始 bytes，用 `decode_typeperf_output` 严格识别后规范为 UTF-8 | 四类编码 fixture |
| 23 | DSO 配置无效或活动配置未切换 | 用简单字符串写复杂 ACF，或只导入不切换/读回活动配置 | 完整 ACF 副本事务，只切换批准的活动配置并精确读回 | FakeDesktop 成功/失配/异常回滚/恢复 |
| 24 | 核数判断矛盾 | 混淆 engine、variation 和 MPI | 按时间重叠与 profile 解释 | 资源模型断言 |
| 25 | 合法任务因无 GPU 失败 | 硬编码 GPU 期待 | 依据配置与实际支持 | CPU-only 回归 |
| 26 | 中断后整批重跑 | 只信进程状态，无离线对账 | 每点回执并只补 missing | resume 证据测试 |
| 27 | 用户中止被归为崩溃 | 未区分 cancel 与异常 | 保存部分 profile 并单独分类 | 用户取消 fixture |
| 28 | 修复失败后完成点丢失 | 异常前未写 checkpoint | 先原子写 checkpoint 再退出 | 故障注入测试 |
| 29 | 通用 runner 泄露项目参数 | 把研究参数硬编码到脚本 | 全部移入配置/adapter | 隐私与常量扫描 |
| 30 | 一次性崩溃补丁进入发布 | 将历史机器修复当通用逻辑 | 仅保留去标识化诊断方法 | 发布文件白名单 |
| 31 | manual engine 正常运行被判失败 | 要求每点等于总核数 | 检查合法拆分和总预算 | manual4 资源 fixture |
| 32 | Optimetrics 正常完成被判失败 | 强求每点通用完成文本 | 用批级+点级证据组合 | normal-message-optional 回归 |
| 33 | 本地回执外发泄露身份 | operational receipt 含路径、工程名和宿主身份 | 生成独立 shareable schema 副本，并在脱敏后递归扫描路径 | 标点后路径、身份脱敏与 schema 拒绝回归 |
| 34 | MPI 或 variation 并发判断失真 | 把 GUI engine 数当作实际并发 | 对账时间重叠、allocation 和 profile | 资源语义合同 |
| 35 | 任意非空文本被判为完成 | 只检查文件存在、哈希和自报布尔值 | 使用三类严格 JSON 证据 | 旧式伪证据拒绝 |
| 36 | 四任务重叠时超出总核数 | 只检查单任务分配 | 重算半开时间区间的并发核数峰值 | 4×2/8 通过、4×3/8 拒绝 |
| 37 | profile 与 allocation/sweep 漂移 | 三类证据分别检查 | 绑定 setup、variation、UTC、频率、核数和 MPI | 跨证据一致性回归 |
| 38 | 返回码为零但 diagnostics 含异常 | 只信阻塞调用返回 | 保守拒绝 crash/cancel/traceback/fatal | 四类异常 token 回归 |
| 39 | 可分享回执遗漏标点后的路径 | 路径检测依赖空白或字符串起点 | 全标量检测并执行脱敏后不变量扫描 | 盘符、UNC、POSIX 标点 fixture |
| 40 | 非整除扫参生成越界末点 | 直接 round 区间数 | 配置阶段校验整除并钳定 stop | `0:0.1:0.3` 与非整除回归 |
| 41 | 多个 variation 复用同一 NFD 路径 | NFD 未绑定导出上下文，或把路径复用与对称内容相同混为一谈 | 绑定 variation/场类型/setup/频率；同路径拒绝，不同路径同 SHA 仅诊断 | 同路径拒绝与对称内容诊断回归 |
| 42 | 工程名与 AEDT 文件名漂移 | 工程名和路径分别配置 | 强制 project name 等于 `.aedt` stem | 名称不一致回归 |
| 43 | 空目录快照被写成路径缺失 | 只用条目数量推断存在性 | 分开记录 exists/is_directory/empty | missing/empty/populated 回归 |
| 44 | 旧运行证据混入当前 checkpoint | 只校验存在和哈希，未限制证据根 | completion/批证据绑定 receipt_dir，NFD 绑定 nfd_dir | completion/checkpoint/JSON/NFD 越界拒绝 |
| 45 | 输入或副本哈希冒充导入后 ACF 哈希 | 混淆输入/副本校验、vendor 返回与完整内容读回 | 明确来源，固定两个 content-readback false 字段 | 成功和回滚回执均不得出现伪 after-content claim |
| 46 | 默认离线命令被误当成实时执行 | 忽略 `--execute` 与身份/payload 条件 | 分开记录 intent 和 live request；实时参数只随 `--execute` 使用 | CLI 组合参数回归，普通 CPython production 拒绝 |
| 47 | 未经同安装 IronPython 编译完整执行单元 | 把 CPython AST、裸 payload 或外部 probe 当目标证据 | live identity 后自动运行同安装 probe v2 | 错安装/身份/adapter/SHA 全拒绝 |
| 48 | solver 调用返回被写成 formal completion | 把阻塞返回等同五段结果证据闭环 | 固定 pending 状态，结果只写 validated artifact | live 状态与结果语义隔离 |
| 49 | 用户中止后立即补算 | 把控制器中止当作 solver 已停止 | 状态 unknown、code 130；新连接重新审计 idle | busy/异常/非法 idle 拒绝 |
| 50 | 持久身份材料泄露或被覆盖 | 忽略 identity JSON 的用户/PID/端口/session 等敏感字段 | 仅显式绝对路径持久化，父目录预存，目标碰撞拒绝，原子移动 | 临时默认、相对路径和覆盖拒绝回归 |
| 51 | NFD 导出从未验证 getter 猜源 | 虚构 `GetAllSource*` 或缺少源/身份/profile 绑定 | 强制 `source_contract`、`identity_binding`、`profile_auditor` | 缺失/漂移合同在任何 AEDT 调用前失败 |
| 52 | sweep 提交模式与调用入口不一致 | 批处理和单点共用一个 blocking method 描述 | `submission_mode` 严格映射 SolveSetup/Analyze，单点基数为一 | mode、method、point_count 交叉回归 |
| 53 | 把场类型拼入 solution 名 | 混淆 base solution 与 `ScatteredFields` | 固定 `<setup> : Sweep`，场类型单列 | solution/setup/field type 回归 |
| 54 | 实时工件越出受控根 | identity、payload 或 receipt 来自其他运行 | 连接前再次比较 receipt/payload 根 | 三类越界与路径漂移拒绝 |
| 55 | execute 未落原始回执 | 只输出 stdout 或同次生成 shareable | 强制受控根原始 receipt，事后另行脱敏 | 四命令参数组合回归 |
| 56 | DesktopPlugin 模块被遮蔽 | cwd/PYTHONPATH 或其他安装的同名模块被加载 | 只从 bundled CPython 所属 v261 固定根加载 | 影子模块/错安装拒绝 |
| 57 | endpoint 被当作 Native gRPC | transport 与对象协议混用 | 固定为 DesktopPlugin localhost listener | transport/listener owner 回归 |
| 58 | adapter 顶层副作用导致 payload 漂移 | import/helper/class 或动态加载改变执行单元 | 精确模块级白名单并直接嵌入源码 | 两次重渲染逐字节一致 |
| 59 | probe 未绑定 adapter 与 live identity | 裸载荷 probe 被跨实例复用 | 当次生成 v2 并绑定 adapter/identity/PID/version | 缺字段、过期和复用拒绝 |
| 60 | resume 绕过实时 idle audit | 旧空闲文件导致重叠补算 | 同一连接调用 `AreThereSimulationsRunning` | busy/异常/非法类型拒绝 |
| 61 | 有限地面定位漂移 | 使用旧式单标量高度或忽略中心换算 | 只用 center/width/height 推导 | 额外旧字段与错角点拒绝 |
| 62 | PTD 属性字符串不精确 | 近似文本未启用目标设置 | 固定并读回 `PTD Correction` | 其他字符串拒绝 |
| 63 | 16 列 NFD 沿用旧索引 | 坐标和复场错位但仍可解析 | 固定 2026.1 零基列映射 | 错列/错坐标/零场拒绝 |
| 64 | 脱离 live connection 导出 | 陈旧 design 指向错误工程或 setup | 从连接重新读回 Desktop/project/design/setup | stale design 漂移拒绝 |
| 65 | 导出缺 parent 或 export receipt | 文件存在但来源不可追溯 | 强制父实时回执与独立原子导出回执 | 错 variation/状态/路径拒绝 |
| 66 | validated artifact 被升级为 solver 完成 | 混淆导出可验证性和求解证明 | scope 固定 export-only，solver/formal false | 旧完成状态或 true 标志拒绝 |
| 67 | shareable 泄露 endpoint 端口 | 脱敏键表漏掉插件/gRPC 端口别名 | 递归删除端口并复扫 | 嵌套端口字段回归 |
| 68 | CLI ACF 未绑定配置合同 | 只查存在/非空，允许第三个文件进入事务 | 同查配置角色、规范路径与当前 SHA-256 | 未配置路径和同内容不同路径在连接前拒绝 |
| 69 | 目标与回滚内容相同 | 只比较路径，回滚仍导入目标状态 | 路径和 SHA-256 均须不同 | 不同路径同哈希在连接前拒绝 |
| 70 | ACF 检查后被替换 | 检查与使用间存在 TOCTOU | 源前后、流式摘要、副本和 vendor 调用前后全复核 | 源漂移、O_EXCL 碰撞、调用中篡改回归 |
| 71 | vendor 仍读取原始路径 | 建了快照但 adapter 传回 CLI 路径 | adapter 绑定 snapshot root，import 只接受根内文件 | 目标和回滚调用均不得等于原路径 |
| 72 | vendor 返回被当内容读回 | 将 `None`/`True` 升级为完整 ACF 已落地 | 返回、活动名和内容读回分列 | 两个 content-readback false 字段固定 |
| 73 | 回滚失败仍写成功 | 回滚异常被原异常覆盖 | 独立记录 import/switch/readback 和错误 | `rollback_failed` 且 `verified=false` |
| 74 | 只读 audit 意外写状态 | audit 与 mutation 分支未隔离 | audit 只允许活动配置名 Get | 无两个 Set 调用且只 Release 一次 |
| 75 | parent 动作与 sweep 证据互换 | 只在 sweep 内核对 mode/method | 将 parent action、提交模式和有序点集共同绑定 | run/pilot/resume 合法与互换组合回归 |
| 76 | 导出解标签与目标点脱钩 | 只核对 NFD 内容，不重验解快照 | 唯一映射 design key、available snapshot 与 intrinsic frequency | 错键、歧义键和错频率拒绝 |
| 77 | Windows runner 把长路径与 8.3 短路径判成不同目录 | 对现有目录执行字面 `Path` 相等 | 保留失败路径并用 `os.path.samefile` 核对文件身份；不放宽受控根 | Windows/Ubuntu 双平台 CI |

第 77 项是在首次公开推送时发现的发布期问题：本机和 Ubuntu 均通过，
Windows runner 的临时目录同时出现 `runneradmin` 与 `RUNNER~1` 表示。
快照内容、哈希和事务证据都正确，失败仅来自测试的字面路径比较。修复采用
文件身份等价判断，而不是字符串替换或关闭越界门；详细过程见
[故障模式与回归防护.md](故障模式与回归防护.md)。

## 11. 交付清单

交付前逐项确认：

- 配置中没有私有路径、凭据或未替换占位；
- source adapter 是实际审阅版本且哈希匹配；
- 工程和运行根在隔离目录；
- 求解和注册表授权状态写清楚；
- 所有 intent 都标明是否实际提交；
- 每个 variation 的 profile/NFD/回执可追溯；
- NFD 频率、坐标、列映射和非零分量通过；
- 背景扣除和 `u^H E`/`u^T E` 选择有说明；
- 资源结论区分总核数、点内 MPI 和点间并发；
- 无限地面需求没有被有限地面结果冒充；
- 结论按合同、离线、宿主、求解和物理层级表达。
