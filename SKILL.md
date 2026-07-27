---
name: hfss-sbr-agent
description: Use only when explicitly invoked for HFSS 2026.1 SBR+ modeling preparation, rotating-target Optimetrics sweeps, DesktopPlugin identity auditing, DSO planning, NFD validation, evidence-bound resume, postprocessing, or host-boundary debugging.
---

# HFSS SBR+ Agent

## 核心规则

1. 仅在用户明确调用 `$hfss-sbr-agent` 时使用本技能；不要根据普通的 HFSS、雷达或电磁问题隐式触发。
2. 默认保持只读。先审计配置、路径、版本、证据和宿主，再提出任何会生成文件或改变状态的步骤。
3. 不启动或关闭 AEDT/HFSS，不控制 GUI。CLI 默认离线；只有 `build`、`pilot`、`run`、`resume` 和三个 `dso-*` 命令显式给出 `--execute` 时，才允许通过固定的 HFSS 2026.1 DesktopPlugin 连接已批准实例。普通 CPython、动态 adapter 和未批准宿主均失败关闭。
4. 将“准备/生成意图”与“实际执行”分开陈述。无 `--execute` 时，`build` 只生成 IronPython 建模载荷，`pilot`、`run` 只生成未提交意图，`resume` 只对账，`dso-audit` 只审计配置绑定的 ACF，`dso-configure`、`dso-restore` 输出 `state: not_submitted`；`attached-pre` 只校验身份合同。
5. 对求解执行双门：配置中 `safety.allow_solve: true`，并且命令行显式给出 `--allow-solve`。缺少任一门时停止。
6. 对注册表变更执行双门：配置中 `safety.allow_registry_mutation: true`，并且命令行显式给出 `--allow-registry-mutation`。缺少任一门时停止。
7. 不把退出码 0 当作物理正确或求解完成。检查绑定、哈希、批分配、离散扫频、每个 variation 的 profile、NFD、父实时回执和导出回执；只有 transient identity/request/probe 执行短时新鲜度门，持久结果证据只拒绝未来时间。
8. 不覆盖现有工程、运行根或载荷。为每次工作使用新的 `run_root`；保留原始工程、日志、NFD、profile、回执和哈希。
9. 不把离线测试、静态接口合同或生成的脚本称为 HFSS 实机验证。明确标注验证层级。
10. 公共 source adapter 是脱敏、参数化的 SARR/FFD Custom Parametric Array
    与 `ScatteredFields` 模板；示例 YAML 故意使用占位输入路径和全零
    SHA-256 令 preflight 失败。复制真实输入、审计 adapter 并更新哈希后才可
    进入实时建模。
11. 原始回执是 `local_traceable` 本地证据，可能含绝对路径和宿主身份，不得直接外发。所有实时 `--execute` 必须把原始回执持久写入 `exports.receipt_dir`，并禁止同时使用 `--shareable`；需要分享时，在实时动作结束后用 `redact-receipt` 生成不同 schema 的不可操作副本。
12. SARR/FFD 会在生成载荷和实时重渲染时重算哈希，但当前版本不自动建立
    输入副本。若输入目录可能被并发修改，先复制到当前 `run_root` 下的只读
    受控目录并更新配置；不得把这一哈希门宣称为并发抗篡改隔离。

## 宿主边界

- 在普通 CPython 中运行统一 CLI、配置校验、哈希、NFD 审计、回执对账和静态脚本检查。
- 在 HFSS 2026.1 自带 CPython 中处理已批准的 DesktopPlugin 连接与身份匹配；生产模块只能从同一 `AnsysEM/v261/PythonFiles/DesktopPlugin` 安装根加载。Windows 包装器验证进程、版本、listener 所有权和会话，并记录 owner、创建时间及 desktop configuration。
- 在同一 HFSS 安装自带的 IronPython 2.7 中对完整建模执行单元运行 compile-only probe v2；通过后才由 DesktopPlugin `RunScript` 执行载荷。载荷采用 `ScriptEnv.Initialize(...)` 与 `ScriptEnv.Release()` 生命周期；不得把 `Release()` 替换为关闭桌面。
- DesktopPlugin endpoint 是插件的 localhost listener，不是 Native gRPC 端口；不得用 gRPC 发现、启动或 API 语义替代它。
- 不在普通 Python 中假定 `ScriptEnv`、`oDesktop` 或 AEDT COM 对象存在。
- 读取 [HFSS2026_1接口与宿主边界.md](references/HFSS2026_1接口与宿主边界.md) 后再设计实时宿主动作。

## 工作流程

### 1. 审计请求

- 确认用户明确调用了本技能。
- 确认是只读审计、载荷准备、意图生成、证据对账、后处理还是显式实时执行。
- 对不清楚的项目根、HFSS 版本、频率、旋转变量、近场格式、授权范围先提问。

### 2. 读取任务参考

- 先读 [配置合同与命令接口.md](references/配置合同与命令接口.md) 获取字段、命令、返回码和回执合同。
- 进行端到端设计、旋转板、Optimetrics、NFD 或证据链工作时，再读 [HFSS_SBR自动化建模与调试指南.md](references/HFSS_SBR自动化建模与调试指南.md)。
- 排查失败或设计回归测试时，再读 [故障模式与回归防护.md](references/故障模式与回归防护.md)。
- 涉及宿主、接口、无限地面或 Hybrid 限制时，再读 [HFSS2026_1接口与宿主边界.md](references/HFSS2026_1接口与宿主边界.md)。
- 需要起始配置时复制 [rotating_plate.example.yaml](references/rotating_plate.example.yaml)，不要直接运行占位配置。

### 3. 建立隔离配置

- 使用绝对路径。
- 令 `run_root` 成为 `workspace` 的严格子目录。
- 令 `.aedt` 工程和所有导出目录位于 `run_root` 内。
- 固定 `toolchain.version: "2026.1"`、`toolchain.host: "localhost"`、`sbr.solution_type: "SBR+"`。
- 保持 `ground.infinite: false`；SBR+ 与 Hybrid Region 不支持无限大地面。
- 用 `ground.center: [x,y,z]` 定位有限地面；不另设地面竖直标量字段。
- 固定 `sbr.ptd_simulation_settings: "PTD Correction"`。
- 对 HFSS 2026.1 真实 16 列 NFD 使用零基索引：坐标 `[1,2,3]`，
  `Ex=[4,5]`、`Ey=[6,7]`、`Ez=[8,9]`。
- 计算并填入经审计 source adapter 的真实 SHA-256；不要保留示例中的全零占位。

### 4. 先运行离线审计

```powershell
python -B scripts/hfss_sbr.py audit --config <config>
python -B scripts/hfss_sbr.py preflight --config <config>
```

- 将 `audit` 视为合同与路径观察。
- 将 `preflight` 视为新运行根、工程不存在、source adapter 文件/哈希/静态安全门。
- 任一门失败时修复配置或隔离路径，不绕过检查。

### 5. 生成建模载荷

```powershell
python -B scripts/hfss_sbr.py build --config <config> --output <payload.py>
```

- 将载荷保存在 `exports.payload_dir` 内。
- 不使用 `--overwrite`；当前实现会拒绝覆盖。
- 静态验证生成的载荷；记录载荷及其回执哈希。
- source adapter 顶层只允许可选 docstring 和一个精确签名的
  `create_source(oDesktop,oProject,oDesign,parameters)`；禁止 import、helper、
  class 和顶层执行语句，只允许固定 AEDT/纯 Python 调用白名单。其源码会直接
  嵌入确定性载荷，live request 会重新渲染并逐字节比较。
- 在实时执行前人工复核几何、材料/边界、SBR+ 设置、近场线、Optimetrics 和 source adapter。
- 只有明确需要实时建模时才追加
  `--execute --identity-evidence <identity.json> --receipt <live-build.json>`；
  `build` 使用本次 `--output` 载荷，通过固定 DesktopPlugin 执行并读回
  工程/设计/setup 绑定。载荷必须位于 `exports.payload_dir`，identity 与原始
  live receipt 必须位于 `exports.receipt_dir`。
- 不接收调用者提供的 probe 文件。固定 runner 在连接并读回 live identity 后，
  调用同一 HFSS 2026.1 安装的 bundled IronPython，产生短时
  `hfss_sbr_agent/ironpython_compile_probe/v2`。它编译“载荷+已嵌入 adapter”
  完整执行单元，并绑定 payload/adapter/identity 哈希、Desktop PID 与版本。
- `model_built_and_read_back` 只表示建模调用返回且绑定读回，不表示求解或
  formal completion。

### 6. 校验已附着身份

```powershell
python -B scripts/hfss_sbr.py attached-pre --identity-evidence <identity.json>
```

- 将此命令视为身份合同校验，不视为已连接。
- 默认 stdout 是本地可追溯回执；本地身份回执只能写在 identity evidence 所在目录，跨出该目录的外发文件必须显式使用 `--shareable`。
- 在 Windows 实时流程中通过 `scripts/invoke_attached_aedt.ps1` 生成短时有效的进程身份材料。
- 包装器默认使用并删除临时身份材料。只有调用者明确给出
  `-PersistIdentityEvidencePath <absolute.json>` 时才持久化；该文件含用户、
  PID、端口、会话、创建时间和 desktop configuration，属于敏感本地证据。
  路径必须绝对、父目录已存在、目标不存在；包装器拒绝覆盖。供
  `--execute` 使用时，目标还必须位于本次配置的 `exports.receipt_dir`，并在
  60 秒新鲜窗口内消费。
- 不把包装器记录值误写成已批准值。外部审批层还必须把 owner 与当前用户、给定会话与当前会话、记录的创建时间和 desktop configuration 与预期目标逐项比较。
- 对附着桌面只执行 `ScriptEnv.Release()`；不得 `Shutdown`、`Quit` 或终止宿主。

### 7. 审计或事务式配置 DSO

```powershell
python -B scripts/hfss_sbr.py dso-audit --config <config> --acf <file.acf>
```

- `--acf` 必须与 `config.dso.target_acf` 或 `rollback_acf` 的规范路径和
  SHA-256 同时匹配；任意第三个文件、内容漂移以及目标/回滚同哈希都拒绝。
- 不带 `--execute` 时只生成审计或 `not_submitted` 意图，不连接 Desktop。
- `dso-audit --execute` 只调用活动配置名读回，不调用任何写接口。实时
  `dso-configure`/`dso-restore` 还必须提供新鲜身份、受控原始回执、显式
  `--rollback-acf`，并同时通过配置门与命令行注册表门。
- 连接前把事务目标和回滚 ACF 分别复制到
  `exports.receipt_dir/dso_snapshots`：用 `O_EXCL` 创建、校验源前后与副本
  SHA-256、封为只读。`SetRegistryFromFile` 只能读取该副本，并在调用前后
  立即重算副本哈希。
- 固定 API 只有 `SetRegistryFromFile`、
  `GetRegistryString('Desktop/ActiveDSOConfigurations/HFSS')` 和
  `SetRegistryString`。事务失败时导入显式回滚副本，恢复原活动名并精确读回。
- HFSS 接口不提供本合同可验证的完整 active ACF 内容读回；回执必须保持
  `content_readback_supported=false`、`after_acf_hash_read_back=false`。
  输入/副本哈希和 vendor 返回值不能表述成导入后完整 ACF 哈希。
- 附着 GUI 只执行 `ScriptEnv.Release()`；禁止关闭用户桌面会话，禁止直接
  拼写复杂 DSO 注册表字符串。

### 8. 先生成 pilot 意图

```powershell
python -B scripts/hfss_sbr.py pilot --config <config> --allow-solve --output <pilot.json>
```

- 先检查配置内的求解门。
- 默认仍不启动求解。只有追加
  `--execute --identity-evidence <identity.json> --payload <payload.py> --receipt <live-pilot.json>`
  才通过固定 DesktopPlugin 对第一个 variation 调用 `Design.Analyze`。
- 求解双门仍必须同时通过。返回
  `solver_call_returned_evidence_pending` 后继续验证分配、单点 sweep、profile
  与 NFD，不能据此扩展或宣称完成。

### 9. 生成完整运行意图

```powershell
python -B scripts/hfss_sbr.py run --config <config> --allow-solve --output <run.json>
```

- 仅在 pilot 证据通过后生成全部 variation 意图。
- 只有追加
  `--execute --identity-evidence <identity.json> --payload <payload.py> --receipt <live-run.json>`
  才通过固定 DesktopPlugin 调用一次 `Optimetrics.SolveSetup`。
- 不从 GUI 的 engine 数推断并发；用时间重叠、分配记录、profile 和 MPI 证据解释实际并发与核数。

### 10. 对账与缺失点恢复

```powershell
python -B scripts/hfss_sbr.py status --config <config> --checkpoint <checkpoint.json>
python -B scripts/hfss_sbr.py resume --config <config> --checkpoint <checkpoint.json>
```

- checkpoint 只信任带 SHA-256 的结果工件回执引用，不信任任何自报结果列表。
- 每个 `variation_completion` 只能声明 `status: validated_result_artifact`、
  `completion_scope: validated_export_artifact_only` 和
  `solver_completion_attested: false`；它不是 solver/formal completion。
- 只接受绑定、哈希一致的 allocation/sweep/profile、可重解析 NFD、父
  `live_execution` 与 `live_profile_nfd_export` 回执。checkpoint、结果回执和
  JSON 证据必须位于 `exports.receipt_dir`，NFD 必须位于
  `exports.nfd_dir`。
- 默认将输出理解为缺失 variation 清单，不提交补算。只有显式 `--execute`、
  `--allow-solve`、`--identity-evidence`、`--payload` 和原始 `--receipt`
  齐全时，才进入补算流程。
- 每次 `resume --execute` 都必须先在同一 live connection 上调用
  `oDesktop.AreThereSimulationsRunning`。只有返回合法 idle，才逐个对 missing
  variation 调用 `Design.Analyze`；不接受调用者提供的 idle JSON。
- 控制器超时只表示调用方失去等待结果，不证明求解器已经停止；在取得独立的宿主空闲/进程结束证据前，不得杀进程、补算或整批重跑。
- `user_interrupted_solver_state_unknown` 表示用户只中止了控制器，求解器状态未知；
  回执固定 `resume_allowed: false`。后续只能重新执行 live idle audit，不能用
  旧文件替代。

### 11. 后处理

```powershell
python -B scripts/hfss_sbr.py postprocess --config <config> --measured <json> --background <json> --weights <json>
python -B scripts/hfss_sbr.py postprocess --config <config> `
  --measured-nfd <target.nfd> --background-nfd <background.nfd> `
  --component Ez --weights <json>
```

- JSON 向量模式与 NFD 文件模式严格互斥。JSON 模式要求
  `--measured/--background` 成对；NFD 模式要求
  `--measured-nfd/--background-nfd/--component` 三者齐全。
- NFD 模式先完整执行频率、行列、有序坐标、有限性与必需非零分量审计，再核对
  两份 NFD 坐标完全一致；`--component` 必须属于配置
  `near_field.component_columns`。
- 先做复数背景场相减。
- 省略 `--weights` 时当前实现使用全 1 复权并求和；不要把省略权重理解为只做背景扣除。
- 默认使用共轭综合 `u^H E`；只有明确需要非厄米形式时才使用 `--non-hermitian` 得到 `u^T E`。
- CLI 不接受动态合成代码；脚本级接口才允许传入可调用 combiner。
- 检查维度、有限性、非空、坐标顺序、分量映射和单位。

### 12. 验证与交付

```powershell
python -B scripts/hfss_sbr.py validate --config <config> --nfd <file.nfd> --input-receipt <receipt.json>
python -B scripts/hfss_sbr.py validate --config <config> --nfd <file.nfd> --shareable --receipt <public.json>
python -B scripts/hfss_sbr.py redact-receipt --input <local-receipt.json> --output <public.json>
python -B scripts/hfss_sbr.py selfcheck
python -B -m unittest discover -s scripts -p "test_hfss_sbr*.py" -v
```

- 对普通辅助脚本使用 `--script-mode strict`。
- 仅对生成的建模载荷使用 `--script-mode model_payload`。
- 两种静态模式都按可调用来源失败关闭，并拒绝禁用方法引用、反射命名空间和动态调用目标；它们是纵深防护，不是 Python 沙箱，不能替代对待执行哈希文件的人工审阅。
- 两种模式还执行保守的 IronPython 2.7 语法子集门；它不等于实机编译。
  实时 `build --execute` 由固定 runner 在 live identity 读回后自动调用同一
  安装的 bundled IronPython probe v2；调用者不能注入 probe 回执。
- 带配置命令的本地 `--receipt` 只能写入 `exports.receipt_dir`；`attached-pre` 的本地回执只能写在 identity evidence 所在目录，其他位置只允许 `--shareable` 副本。
- 任一命令带 `--execute` 时必须显式写原始 `--receipt`，并禁止
  `--shareable`；离线命令仍可直接生成可分享副本。
- 可分享副本使用 `hfss_sbr_agent/shareable_receipt/v1`，保留安全哈希和判断结果，但删除路径、项目/设计名、adapter 标识及本地进程身份；它不能用于 `validate`、`resume` 或其他运行证据门。
- 实时 profile/NFD 导出不是第 16 个 CLI 命令，而是脚本级
  `export_profile_and_nfd(...)`。调用方必须提供已附着的 live connection、
  原始 parent live execution 回执、`source_contract`、`identity_binding`、
  `profile_auditor` 和独立 export receipt 路径；接口固定返回
  `status: validated_result_artifact`、`solver_completion_attested: false`
  与 `formal_completion_created: false`。
- `source_contract` 必须显式给出哈希绑定的 `ScatteredFields`
  `EditSources` 载荷；不得虚构或调用未验证的 `GetAllSource*` 来反推源。
- NFD solution 固定为 `<sbr.setup_name> : Sweep`，`ScatteredFields` 是场类型，
  不能拼入 solution 名。
- 批扫频证据必须含 `submission_mode`：`optimetrics_batch` 严格对应
  `Optimetrics.SolveSetup`；`single_variation` 必须恰好一个点并对应
  `Design.Analyze`。
- 记录命令、退出码、时间、输入/输出路径和 SHA-256。
- 将交付结论分成：合同验证、离线测试、静态建模载荷验证、实时宿主验证、求解证据、物理结论。

## 证据边界

- `audit` 通过：仅证明配置结构与路径关系可接受，不证明 adapter 或 HFSS 可运行。
- `preflight` 通过：证明隔离路径和 adapter 文件/哈希/静态检查通过，不证明载荷能在 AEDT 中执行。
- 离线 `build` 通过：证明载荷已生成且有哈希回执，不证明工程已建立。
- `attached-pre` 通过：证明身份材料符合合同，不证明 CLI 已附着。
- 离线 `pilot`/`run` 通过：证明执行意图已生成，不证明求解已提交。
- 离线 `resume` 通过：证明已有证据可对账并列出缺失点，不证明补算已发生。
- `model_built_and_read_back`：证明实时建模调用返回并读回绑定，不证明求解完成。
- `solver_call_returned_evidence_pending`：证明阻塞求解调用已返回，仍缺
  allocation/sweep/profile/NFD，绝不等于 formal completion。
- `user_interrupted_solver_state_unknown`：证明控制器被用户中止；不证明 solver
  停止，且禁止直接 resume。
- `validated_result_artifact`：只证明导出结果及其五段证据链通过当前合同，不证明
  solver/formal completion，更不证明电磁模型正确或结果与实测一致。
- `validate` 通过：证明指定离线证据满足当前合同，不证明物理正确。

## 停止条件

- 遇到现有工程、非空运行根、哈希不匹配、transient 身份/request/probe 过期、错误绑定或私有路径泄露时停止；不要因持久结果工件年代较久而单独判失效。
- 遇到无限大地面需求时停止当前 SBR+/Hybrid 方案，改为有限地面收敛、阻抗面近似，或评估切换求解器。
- 遇到弹窗、宿主身份漂移、端口复用、用户中止、MPI/DSO 异常或 profile/NFD 缺失时停止扩批，保存证据并分类。
- 未显式 `--execute`、身份材料或求解双门不完整时，只交付审计、载荷、意图和
  对账，不声称已完成 HFSS 操作。
