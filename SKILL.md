---
name: hfss-sbr-agent
description: Use only when explicitly invoked for exact-profile HFSS 2023.1 historical SBR+ evidence work or HFSS 2026.1 live/offline modeling, Optimetrics, DSO, NFD, validation, and debugging.
---

# HFSS SBR+ Agent

## 触发与版本选择

1. 仅在用户显式调用 `$hfss-sbr-agent` 时使用；不要因普通 HFSS、电磁或雷达问题隐式触发。
2. 在读取工程、生成载荷或处理证据前，先要求配置使用 `hfss_sbr_agent/v2`，并选择唯一精确档：
   - `hfss-2023.1-legacy` + `product_version: "2023.1"`：历史兼容档；
   - `hfss-2026.1-live` + `product_version: "2026.1"`：当前实时执行档。
3. 拒绝模糊的 `2023`、`2026`、尚未验证的版本以及“自动选择最近版本”。不得跨档混用工程、宿主、合同、DSO、NFD 或完成回执。
4. v1 配置只可用 `migrate-config` 非覆盖迁移到 `hfss-2026.1-live`；不要自行解释为其他版本。

## 默认安全边界

- 默认离线、只读；先运行 `compatibility`、`audit` 和 `preflight`。
- 不自行启动或关闭 AEDT，不接管窗口。GUI 只用于必要的状态确认，不承担建模、扫参或修复。
- 求解必须同时具有配置中的 `safety.allow_solve: true`、命令行 `--allow-solve` 和显式 `--execute`。
- 注册表变更必须同时具有 `safety.allow_registry_mutation: true`、命令行 `--allow-registry-mutation` 和显式 `--execute`。
- 2023.1 档只允许 `audit`、`preflight`、离线 `build`、离线 `dso-audit`、`validate`、`postprocess`。其实时执行“当前环境未重新认证”；`dso-configure` 与 `dso-restore` 没有正向 ACF 事务证据，必须拒绝。
- 2026.1 实时动作只连接用户已批准的 localhost DesktopPlugin 实例。DesktopPlugin 端口不是 Native gRPC 端口。
- 附着 GUI 只调用 `ScriptEnv.Release()`；不得调用 `Shutdown`、`Quit` 或终止用户桌面进程。
- 控制器超时不证明求解器已停止；用户中止后保持 solver 状态未知，重新确认空闲前不得补算或杀进程。

## 公共接口不变量

- 基础分析使用 `Design.Analyze`。
- Optimetrics 批处理使用 `Optimetrics.SolveSetup`。
- `ScatteredFields` 是场类型，不得拼入 NFD `SolutionName`；solution 固定为 `<setup> : Sweep`。
- DSO 使用受控 ACF 导入、活动配置选择和精确读回，不直接拼写复杂注册表值。
- 每份配置、身份、载荷、NFD 和结果证据都必须绑定 `profile_id`、配置与实际产品版本、宿主适配器 ID、冻结合同 SHA-256 和能力状态。
- 不把退出码 0、非空文件、solver 调用返回、离线 CI 或静态合同通过写成 HFSS 求解完成或电磁模型正确。

## 工作顺序

1. 运行 `compatibility`，核对用户选择的精确档。
2. 读取 v2 配置并执行 `audit`、`preflight`；遇到旧 v1 配置先非覆盖迁移。
3. 根据任务选择宿主：
   - 普通 CPython：配置、哈希、离线验证、NFD/CSV 后处理；
   - 2023.1 AEDT IronPython + 外部 COM：仅解释历史接口，不在当前档执行；
   - 2026.1 bundled CPython + DesktopPlugin：身份绑定与受控实时编排；
   - AEDT IronPython：执行经审计的建模载荷。
4. 建模前人工核对几何、材料、有限地面、源、PTD、近场和扫参定义。
5. 批处理按 Optimetrics 一次提交；中断后只根据严格证据对账缺失点。
6. NFD/CSV 必须核对 profile 绑定、solution、场类型、频率、列、坐标、有限性、非零分量和哈希。
7. 报告时按“合同、离线、宿主、结果工件、求解、物理”分层陈述。

## 文档路由

- 版本选择、配置字段、命令、迁移和回执：读 [配置合同与命令接口](references/配置合同与命令接口.md)。
- 2023.1 COM、历史建模、Optimetrics、NFD 与失败经验：读 [HFSS 2023.1 历史兼容与接口经验](references/HFSS2023_1历史兼容与接口经验.md)。
- 2026.1 DesktopPlugin、身份、实时求解、DSO 与导出：读 [HFSS 2026.1 接口与宿主边界](references/HFSS2026_1接口与宿主边界.md)。
- 旋转板、有限地面、建模、扫参、并行、复场和完整流程：读 [HFSS SBR+ 自动化建模与调试指南](references/HFSS_SBR自动化建模与调试指南.md)。
- 已知故障、证据判读和回归方法：读 [故障模式与回归防护](references/故障模式与回归防护.md)。
- 起始配置只复制 [脱敏旋转板示例](references/rotating_plate.example.yaml)，替换全部占位输入并更新哈希后再运行。

## 物理、证据与隐私边界

- SBR+ 与 SBR+ Hybrid 不提供可静默使用的无限大地面合同。改做有限地面尺寸收敛、有限 CAD 面上的阻抗近似，或重新选择求解器和物理模型。
- 历史工件、当前实机、离线 fixture 和生成脚本是不同证据等级；不要相互替代。
- 原始回执可能含路径、用户、PID、端口和会话，只能留在本地受控目录。外发时另行生成不可操作的脱敏副本。
- 不把 `.aedt`、NFD、FFD、SARR、ACF、研究权值、日志、注册表快照、许可证信息、私有哈希或厂商帮助正文放入公共技能。

## 停止条件

遇到版本不精确、档案不匹配、证据越界、哈希漂移、旧工程不可逆升级风险、宿主身份不清、当前求解状态未知、无限地面要求或授权门不完整时停止；保存证据并请用户确认，不猜测、不降级、不扩大操作。
