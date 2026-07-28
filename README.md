# HFSS_SBR_Agent

`HFSS_SBR_Agent` 是面向 HFSS SBR+ 自动化的可审计 Codex 技能。v2.0.0
把已经取证的两代流程拆成两个精确版本档，避免把旧工程、宿主接口和当前实时
能力混在一起：

- `hfss-2023.1-legacy`：HFSS 2023.1 / 2023 R1 历史兼容档；
- `hfss-2026.1-live`：HFSS 2026.1 / 2026 R1 当前实时执行档。

技能标识仍为 `hfss-sbr-agent`，必须由用户显式调用。它默认离线、只读，不会
自行启动或关闭 AEDT，不会接管 GUI，也不会在授权不完整时提交求解或修改
注册表。

> 支持范围只到上述两个精确版本。2023 R2、2024、2025 及其他版本没有经过
> 本技能验证；模糊的 `2023`、`2026` 或“最近版本”不会自动回退。

## 1. 能解决什么问题

- 审计严格版本化配置、路径、输入哈希和隔离运行根；
- 生成可审阅的 SBR+ IronPython 建模载荷；
- 建立参数化旋转板、有限 PEC 地面、近场线和 Optimetrics 扫参；
- 对照历史 2023.1 COM 工件和当前 2026.1 DesktopPlugin 合同排查接口问题；
- 区分 Optimetrics variation 并发、单点 MPI、总 CPU 预算和 DSO；
- 在中断后根据完成证据只找缺失点，不盲目重跑整批；
- 严格解析 NFD 或历史复数 CSV，做复数背景相减和阵列综合；
- 生成 profile 绑定的本地回执和不可操作的脱敏副本；
- 用离线 fixture、FakeCOM、FakeDesktopPlugin 和 CI 验证控制逻辑。

技能不会把离线测试、静态接口合同、历史工件或 solver 调用返回写成当前
HFSS 已完成求解，更不会据此证明电磁模型正确。

## 2. 安装

下载 Release 压缩包，解压到 Codex skills 目录，使仓库根目录就是技能目录：

```text
%USERPROFILE%\.codex\skills\hfss-sbr-agent\
```

根目录应直接包含 `SKILL.md`、`agents/`、`scripts/` 和 `references/`。
重新打开会话后显式调用：

```text
使用 $hfss-sbr-agent 审计这个 SBR+ 配置，只做离线检查。
```

普通离线命令支持 Python 3.10 和 3.11。安装唯一的普通 Python 依赖：

```powershell
python -m pip install -r requirements.txt
```

## 3. 版本档与证据等级

| 项目 | `hfss-2023.1-legacy` | `hfss-2026.1-live` |
|---|---|---|
| 精确产品版本 | `2023.1` | `2026.1` |
| 定位 | 历史兼容档 | 当前实时执行档 |
| 证据 | 历史实机工件、冻结合同、离线回归 | 已冻结当前接口合同、离线回归和受控实时入口 |
| 当前环境实时状态 | 当前环境未重新认证 | 可在全部身份与授权门通过后执行 |
| 建模宿主 | AEDT IronPython；历史外部 CPython + pywin32 COM | bundled CPython + DesktopPlugin 编排；IronPython 载荷 |
| 新建设计 | 历史调用形状直接创建 SBR+ 设计 | `DrivenModal` 后 `SetSolutionType("SBR+")` |
| 离线 `build` | 支持 | 支持 |
| `pilot/run/resume --execute` | 拒绝 | 支持受控入口 |
| DSO 文件审计 | 支持 | 支持 |
| DSO 实时读写 | 不支持；没有 2023.1 ACF 事务正向证据 | 支持受控 ACF 事务 |
| NFD/复数数据 | 历史 NFD/CSV 严格验证与后处理 | NFD 严格验证、导出合同与后处理 |
| 验证结论 | 历史兼容，不等于本机当前可执行 | 当前执行接口可用不等于某个模型已求解 |

“历史实机工件”表示既有 Savant/profile、Optimetrics 和 NFD 正向记录可用于
冻结兼容合同。由于当前环境没有重新认证 2023.1，它不能写成“本机现在已验证”。

## 4. v2 配置

配置根 schema 使用：

```yaml
schema: "hfss_sbr_agent/v2"
toolchain:
  profile_id: "hfss-2026.1-live"
  product_version: "2026.1"
  host: "localhost"
```

2023.1 配置必须精确改为：

```yaml
schema: "hfss_sbr_agent/v2"
toolchain:
  profile_id: "hfss-2023.1-legacy"
  product_version: "2023.1"
  host: "localhost"
```

`profile_id` 与 `product_version` 必须配对；不允许交叉组合，也不允许用版本
前缀。回执和结果证据还会绑定实际观察版本、宿主适配器 ID、冻结合同 SHA-256
和能力状态，旧档工件不能拿到新档继续使用。

公开旋转板示例在
[references/rotating_plate.example.yaml](references/rotating_plate.example.yaml)。
示例使用合成尺寸、占位输入和全零/全一摘要；它能展示结构，但在替换输入与
哈希前应当在 preflight 失败关闭。

## 5. 快速开始

先查看当前技能认可的精确能力矩阵：

```powershell
python -B scripts/hfss_sbr.py compatibility
```

复制示例并只做离线准备：

```powershell
Copy-Item references\rotating_plate.example.yaml C:\hfss-sbr-workspace\example.yaml
python -B scripts/hfss_sbr.py audit `
  --config C:\hfss-sbr-workspace\example.yaml
python -B scripts/hfss_sbr.py preflight `
  --config C:\hfss-sbr-workspace\example.yaml
```

示例中的 source adapter、FFD/SARR 和 ACF 均为公共占位；必须复制自己的合法
输入到隔离运行根，审阅 adapter，重算哈希，再进入载荷生成。哈希门用于发现
内容漂移，并不等于对不受信任并发写入者提供强隔离。

生成建模载荷默认不会执行：

```powershell
python -B scripts/hfss_sbr.py build `
  --config C:\hfss-sbr-workspace\example.yaml `
  --output C:\hfss-sbr-workspace\runs\example-001\payloads\model.py
```

## 6. v1 迁移到 v2

v1 只有一个已定义解释：精确迁移为 2026.1 当前档。迁移命令拒绝其他 v1
版本、拒绝已是 v2 的输入，也不会覆盖目标：

```powershell
python -B scripts/hfss_sbr.py migrate-config `
  --config C:\hfss-sbr-workspace\legacy-v1.yaml `
  --output C:\hfss-sbr-workspace\migrated-v2.yaml
```

迁移后必须重新运行 `audit` 和 `preflight`。不要用 v1 迁移生成 2023.1
配置；2023.1 配置应从公开 v2 示例复制后明确选择历史档，并重新绑定输入。

## 7. 17 个命令

统一入口：

```text
python -B scripts/hfss_sbr.py <command> [arguments]
```

| 命令 | 作用 | 2023.1 历史档 | 2026.1 当前档 |
|---|---|---:|---:|
| `compatibility` | 输出精确版本能力矩阵 | 支持 | 支持 |
| `migrate-config` | v1 非覆盖迁移到 v2/2026.1 | 不生成 2023 档 | 支持 |
| `audit` | 配置、版本和路径只读审计 | 支持 | 支持 |
| `preflight` | 新运行根、adapter、哈希与静态门 | 支持 | 支持 |
| `status` | 观察或对账 checkpoint | 拒绝 | 支持 |
| `build` | 生成载荷；可选受控执行 | 仅离线 | 离线/受控实时 |
| `attached-pre` | 校验 2026 短时身份材料，不附着 | 拒绝 | 支持 |
| `dso-audit` | 审计配置绑定 ACF | 仅离线文件 | 离线/受控只读 |
| `dso-configure` | ACF 导入与活动配置切换 | 拒绝 | 受控实时 |
| `dso-restore` | 反向事务恢复 | 拒绝 | 受控实时 |
| `pilot` | 首点意图或单点 `Design.Analyze` | 拒绝 | 支持 |
| `run` | 整批意图或 `Optimetrics.SolveSetup` | 拒绝 | 支持 |
| `resume` | 证据对账和缺失点单点补算 | 拒绝 | 支持 |
| `postprocess` | JSON/NFD/历史 CSV 复场处理 | 支持 | 支持 |
| `validate` | 配置、证据、NFD/CSV、脚本验收 | 支持 | 支持 |
| `redact-receipt` | 本地回执生成脱敏副本 | 通用 | 通用 |
| `selfcheck` | 临时目录与 fake host 离线自检 | 通用 | 通用 |

精确参数见 [配置合同与命令接口](references/配置合同与命令接口.md) 和
`python scripts/hfss_sbr.py <command> -h`。

## 8. 两个版本的接口差异

### 8.1 建模合同

2023.1 的冻结历史合同直接用历史 SBR+ 设计调用形状；2026.1 先插入
`DrivenModal`，再调用 `SetSolutionType("SBR+")`。两者的 Native Component、
Custom Array、PTD、近场和 Optimetrics 属性分别冻结并带 sidecar 哈希。

工程从旧版本打开并保存到新版本可能发生不可逆升级。调试时先复制输入快照，
记录原始工程和依赖哈希，在隔离根打开；不要用新版覆盖历史原件，也不要把
升级后的对象读回当作旧版接口证据。

### 8.2 宿主

- 2023.1 历史流程：AEDT 内部 IronPython/ScriptEnv 建模，外部 CPython +
  pywin32 COM 编排。当前技能只生成和验证离线载荷，不附着实机。
- 2026.1 当前流程：HFSS 自带 CPython 通过 DesktopPlugin 显式附着，载荷仍
  由同安装 IronPython 执行。DesktopPlugin listener 不是 Native gRPC。
- 普通 CPython 只做配置、哈希、离线校验和后处理，不假定存在 AEDT 对象。
- GUI 只用于必要的状态确认，不负责建模或修复。

### 8.3 求解

两个版本共同保持接口语义：

- 基础设计或单 variation：`Design.Analyze`；
- Optimetrics 整批：`Optimetrics.SolveSetup`。

2023.1 只保留历史语义与工件验证，不允许当前 `--execute`。2026.1 中 solver
调用返回也只记为 `solver_call_returned_evidence_pending`；还需要 allocation、
sweep、profile、NFD、父实时回执和独立导出回执形成结果工件证据。

### 8.4 近场与导出

`ScatteredFields` 始终是场类型，不拼到 NFD `SolutionName`。solution 使用
`<analysis setup> : Sweep`。每个档的列映射来自自己的配置合同；2023.1
历史 CSV 还要求严格的十列复场格式和 profile 绑定 sidecar。

NFD 存在不等于可用。必须同时检查频率、列数、坐标顺序、有限性、非零分量、
solution、variation、场类型、文件 SHA-256 和版本绑定。

### 8.5 并行与 DSO

手动选择“四任务”描述 variation 调度，不等于每个点使用四个 MPI rank，
也不等于 CPU 一定满载。分别记录总核预算、同时 variation 数、每点分配和
点内 MPI，再按时间重叠重算峰值。

2026.1 DSO 使用“导入 ACF → 选择活动配置 → 精确读回”的事务，不直接构造
复杂注册表字符串。目标和回滚 ACF 均先复制成 `O_EXCL` 只读快照，失败时
显式回滚。2023.1 没有当前 ACF 事务正向证据，所有实时 DSO 写操作拒绝。

官方公共接口资料：

- [Optimetrics 模块通用命令](https://ansyshelp.ansys.com/public/Views/Secured/Electronics/v242/en/Subsystems/HFSS/Subsystems/HFSS%20Scripting/Content/GeneralCommandsRecognizedbytheOptimetricsModule.htm)
- [SBR+ 近场分析](https://ansyshelp.ansys.com/public/Views/Secured/Electronics/v251/en/Subsystems/HFSS/Content/HFSS/NearFieldAnalysisinSBRDesign.htm)
- [Desktop 注册表命令](https://ansyshelp.ansys.com/public/Views/Secured/Electronics/v252/en/Subsystems/HFSS/Subsystems/HFSS%20Scripting/Content/DesktopCommandsForRegistryValues.htm)

仓库只引用公开接口名称和链接，不复制 Ansys 帮助正文。

## 9. 实时执行安全门

实时能力只属于 `hfss-2026.1-live`。求解必须同时满足：

```text
config.safety.allow_solve == true
AND command line contains --allow-solve
AND command line contains --execute
```

DSO 变更必须同时满足：

```text
config.safety.allow_registry_mutation == true
AND command line contains --allow-registry-mutation
AND command line contains --execute
```

此外还需短时身份材料、受控 payload、原始本地回执路径和实时读回。附着用户
桌面完成后只调用 `ScriptEnv.Release()`，不能关闭用户 Desktop。

控制器超时只是“等待端失去确定性”，不证明 AEDT/Savant 停止。用户主动中止
单独分类为 `user_interrupted_solver_state_unknown`；重新确认 live idle 前，
不要补算、重提、终止进程或把部分 NFD 算作完成。

## 10. NFD、CSV 与复数后处理

2026.1 NFD 示例：

```powershell
python -B scripts/hfss_sbr.py validate `
  --config C:\hfss-sbr-workspace\example.yaml `
  --nfd <target.nfd> --nfd-evidence <target.provenance.json>
```

历史 2023.1 CSV 示例：

```powershell
python -B scripts/hfss_sbr.py validate `
  --config C:\hfss-sbr-workspace\legacy-example.yaml `
  --csv <target.csv> --csv-evidence <target.provenance.json>
```

成对后处理会先做复数背景相减：

\[
\mathbf{E}_{\mathrm{net}}
=\mathbf{E}_{\mathrm{measured}}-\mathbf{E}_{\mathrm{background}},
\]

再默认计算共轭综合 \(y=\mathbf{u}^{H}\mathbf{E}_{\mathrm{net}}\)；
`--non-hermitian` 才改用 \(u^T E\)。不要先取幅度再扣背景。

## 11. 证据等级

| 等级 | 能说明什么 | 不能说明什么 |
|---|---|---|
| `audit` | 配置和路径关系可接受 | adapter 或 HFSS 可运行 |
| `preflight` | 输入、哈希和静态门通过 | AEDT 已建模 |
| 离线 `build` | 载荷已生成并绑定合同 | 载荷已在 AEDT 执行 |
| `model_built_and_read_back` | 实时建模调用返回且对象读回 | 求解完成 |
| `solver_call_returned_evidence_pending` | 阻塞调用返回 | 结果或 formal completion |
| `validated_result_artifact` | 结果工件通过当前合同 | solver 证明或物理正确 |
| 历史实机工件 | 某次旧环境存在正向结果 | 当前机器仍可执行 |
| 离线 CI | 代码、fixture 和安全门回归通过 | HFSS 求解、许可证或电磁模型正确 |

所有 operational evidence 都绑定精确 profile。跨档工件即使文件名、频率和
坐标相同，也不得进入同一完成链。

## 12. 物理边界

SBR+ 与 SBR+ Hybrid 不提供可静默使用的无限大地面合同。本技能遇到相关需求
会停止当前方案，并建议：

1. 固定其余参数，对有限地面尺寸做收敛分析；
2. 在适用频率、极化和入射角范围内使用经验证的有限 CAD 阻抗面近似；
3. 若严格半空间、周期或近区耦合是核心问题，重新选择求解类型或求解器。

有限板、等效方向图源、PTD 和近场线都是模型假设。离线接口正确不能替代
几何、材料、网格/射线密度、地面边缘、极化、测量定义和实验校准的物理验证。

## 13. 隐私边界

公共仓库不接收：

- `.aedt`、`.aedtresults`、ASOL、profile、NFD、FFD、SARR 或 ACF；
- 研究权值、科研结果、原始日志、PID、端口、用户名、注册表快照或 WER；
- 许可证信息、凭据、私有哈希、绝对私人路径；
- Ansys 帮助正文、本地 PDF/TXT 副本或厂商二进制。

原始回执可能含本地身份和路径，只用于当前运行根。外发时使用
`redact-receipt` 生成独立的 `shareable_redacted` 副本；该副本不能用于
resume 或完成验收。

## 14. 离线验证

Windows PowerShell 建议明确启用 UTF-8：

```powershell
$env:PYTHONUTF8 = "1"
python -B -m unittest discover -s scripts -p "test_hfss_sbr*.py" -v
python -B scripts/hfss_sbr_selfcheck.py
python -B scripts/hfss_sbr.py compatibility
```

GitHub Actions 在 Windows 和 Ubuntu 上分别使用 Python 3.10、3.11，运行完整
离线测试、selfcheck、技能结构、Python 编译、PowerShell AST、v2 示例、内部
链接和隐私内容门。离线 CI 不依赖 Ansys 安装或许可证，也不等于 HFSS 求解
或电磁模型正确。

## 15. 常见问题

### 为什么 2023.1 不能直接 `--execute`？

已有历史正向工件足以提炼接口经验，但当前环境没有重新认证 2023.1 宿主、
COM 稳定性和 ACF 事务。技能选择明确拒绝，而不是冒险复用 2026.1 连接器。

### Windows 11 是旧版崩溃的根因吗？

不是已证明结论。系统升级与崩溃同时出现只能形成线索；还要对比参考工程、
Save/Analyze 时序、属性、单位、几何规模、Custom Array 和原生崩溃模块。

### 手动选四任务为什么 CPU 仍不一定满？

任务数、variation 并发和 MPI rank 是不同维度。实际利用率取决于每点资源、
重叠时间、求解阶段和模型规模，应以 allocation/profile/时间证据解释。

### `ScatteredFields` 应放在哪里？

它是场类型。NFD `SolutionName` 仍是 `<setup> : Sweep`，不要写成带
`ScatteredFields` 后缀的 solution。

### 控制器超时后可以直接补算吗？

不可以。先保存回执，再在新的受控连接上确认 solver 空闲；超时不等于求解
已经停止。

### 能不能建立无限大地面？

本技能不会在 SBR+/Hybrid 中静默宣称无限地面可用。应做有限尺寸收敛、有限
阻抗面近似，或重选适合该物理的求解器。

## 16. 文档索引

- [技能入口与安全规则](SKILL.md)
- [配置合同与命令接口](references/配置合同与命令接口.md)
- [HFSS 2023.1 历史兼容与接口经验](references/HFSS2023_1历史兼容与接口经验.md)
- [HFSS 2026.1 接口与宿主边界](references/HFSS2026_1接口与宿主边界.md)
- [HFSS SBR+ 自动化建模与调试指南](references/HFSS_SBR自动化建模与调试指南.md)
- [故障模式与回归防护](references/故障模式与回归防护.md)

## 17. 许可证与免责声明

[MIT License](LICENSE)

本项目是独立开源工具，不隶属于 Ansys, Inc.，也不代表获得其认可、担保或
技术支持。Ansys、HFSS、AEDT 及相关名称和商标归各自权利人所有。实时功能
要求使用者具有合法的软件安装与许可证；仓库不分发任何厂商二进制或帮助
文档副本。
