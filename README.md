# HFSS_SBR_Agent

面向 HFSS 2026.1 SBR+ 的可审计自动化技能。仓库提供参数化建模载荷、
Optimetrics 扫参意图与受控实时入口、缺失点恢复、NFD 复场后处理、DSO
事务协议和中文故障指南。默认全部离线、只读；不会自行启动或关闭 AEDT，
不会控制 GUI，也不会在未授权时提交求解或修改注册表。

技能标识：`hfss-sbr-agent`。在 Codex 中必须由用户显式调用，例如：

```text
使用 $hfss-sbr-agent 审计这个 HFSS 2026.1 SBR+ 配置，不要执行求解。
```

## 能力范围

- 严格校验版本化 YAML 配置、路径、哈希和隔离运行根；
- 生成可审阅的 HFSS IronPython 2.7 SBR+ 建模载荷；
- 通过固定 HFSS 2026.1 DesktopPlugin runner 受控执行
  `build/pilot/run/resume`；
- 建立参数化旋转目标、有限 PEC 地面、近场线和 Optimetrics 扫参；
- 区分 variation 并发、点内 MPI、总 CPU 预算和 DSO 配置；
- 对账缺失 variation，并在每次实时恢复前审计当前 solver 是否空闲；
- 严格解析 16 列 NFD，做复数背景相减和 \(u^H E\)/\(u^T E\) 合成；
- 生成本地可追溯回执，并另行制作不可操作的脱敏副本；
- 提供离线单元测试、FakeDesktop DSO 测试和 GitHub Actions。

本技能不把离线检查写成 HFSS 实机验证，也不把结果工件通过写成 solver
或 formal completion。SBR+ 与 SBR+ Hybrid 不支持无限大地面；相关请求会
转为有限地面尺寸收敛、有限 CAD 面的阻抗近似，或在重新确认求解器后改用
其他方案。

## 安装

将发布压缩包解压到 Codex skills 目录，使仓库根目录同时也是技能目录：

```text
%USERPROFILE%\.codex\skills\hfss-sbr-agent\
```

目录中应直接看到 `SKILL.md`、`agents/`、`scripts/` 和 `references/`。安装
后重新打开会话，再显式调用 `$hfss-sbr-agent`。

离线命令要求 Python 3.10 或更高版本；GitHub Actions 使用 Python 3.11。
首次使用前安装唯一的普通 Python 依赖：

```powershell
python -m pip install -r requirements.txt
```

`--execute` 实时命令必须由 HFSS 2026.1 随附的 CPython 启动，普通系统
Python 会被拒绝。以下示例中的安装根由使用者按本机合法安装位置填写：

```powershell
$hfssInstallRoot = "<HFSS 2026.1 AnsysEM 安装根>"
$hfssPython = Join-Path $hfssInstallRoot `
  "commonfiles\CPython\3_10\winx64\Release\python\python.exe"
& $hfssPython -m pip install -r requirements.txt
& $hfssPython -B scripts\hfss_sbr.py build --config <配置.yaml> `
  --output <载荷.py> --execute `
  --identity-evidence <identity.json> --receipt <live-build.json>
```

实时执行仍须满足下文的身份、路径、回执和双授权门；换用随附解释器本身
不会自动取得求解或注册表修改权限。

## 离线快速开始

复制示例配置：

```powershell
Copy-Item references\rotating_plate.example.yaml <你的配置.yaml>
```

公共 source adapter 是脱敏的 SARR/FFD Custom Parametric Array 与
`ScatteredFields` 模板。示例 YAML 故意保留占位输入路径和全零 SHA-256；
先换成自己的输入、完成审计并写入真实哈希。

当前版本会在载荷生成和实时重渲染时重新核对 SARR/FFD 哈希，用于发现误改
和路径漂移，但不会自动复制这两类可能很大的输入文件。若输入目录存在不受
信任的并发写入者，应先把输入复制到当前 `run_root` 下的只读受控目录，再
把该路径与哈希写入配置；不要把哈希检查表述成对并发篡改的强隔离。

```powershell
python -B scripts/hfss_sbr.py audit --config <配置.yaml>
python -B scripts/hfss_sbr.py preflight --config <配置.yaml>
python -B scripts/hfss_sbr.py build --config <配置.yaml> --output <载荷.py>
python -B scripts/hfss_sbr.py selfcheck
```

这些命令不会运行 HFSS 求解。离线 CI 也不依赖 Ansys 安装或许可证。

## 统一命令入口

```text
python -B scripts/hfss_sbr.py <command> --config <配置文件>
```

15 个命令为：

```text
audit  preflight  status  build  attached-pre
dso-audit  dso-configure  dso-restore
pilot  run  resume  postprocess  validate
redact-receipt  selfcheck
```

参数与回执的精确合同见
[配置合同与命令接口](references/配置合同与命令接口.md)。

## 实时执行安全门

实时路径只连接用户已经批准的 HFSS 2026.1 localhost DesktopPlugin 实例。
endpoint 是 DesktopPlugin listener，不是 Native gRPC 端口。固定 runner
只从当前 HFSS 自带 CPython 所属安装根加载插件模块，并在 live identity
读回后调用同一安装的 bundled IronPython compile-only probe v2。

所有 `--execute` 必须：

1. 使用短时有效、绑定当前 Desktop PID/版本/会话的 identity evidence；
2. 显式把原始 `--receipt` 写入配置的 receipt 目录；
3. 禁止在同一命令使用 `--shareable`；
4. 对求解命令同时满足配置 `allow_solve: true` 和 `--allow-solve`；
5. 使用当前配置重新渲染且字节完全一致的 payload。

示例：

```powershell
python -B scripts/hfss_sbr.py build --config <配置.yaml> `
  --output <载荷.py> --execute `
  --identity-evidence <identity.json> --receipt <live-build.json>

python -B scripts/hfss_sbr.py run --config <配置.yaml> `
  --allow-solve --output <run-intent.json> --execute `
  --identity-evidence <identity.json> --payload <载荷.py> `
  --receipt <live-run.json>
```

调用返回只产生有界状态。求解结果还需要 allocation、sweep、profile、NFD、
父实时回执和独立导出回执共同闭合。需要外发时，在实时动作结束后另行执行：

```powershell
python -B scripts/hfss_sbr.py redact-receipt `
  --input <local-receipt.json> --output <public.json>
```

## NFD 后处理

兼容 JSON 复向量：

```powershell
python -B scripts/hfss_sbr.py postprocess --config <配置.yaml> `
  --measured <json> --background <json> --weights <json>
```

也可直接处理两份 NFD：

```powershell
python -B scripts/hfss_sbr.py postprocess --config <配置.yaml> `
  --measured-nfd <target.nfd> --background-nfd <background.nfd> `
  --component Ez --weights <json>
```

两种模式互斥。NFD 模式先审计频率、行列、有序坐标、有限性和非零分量，
再核对两份文件坐标一致，之后做逐点复数背景相减。默认使用 \(u^H E\)，
`--non-hermitian` 改为 \(u^T E\)。测量与背景不得指向同一规范路径；
不同路径若内容 SHA-256 完全相同仍允许处理，但回执会将
`identical_content_distinct_paths` 标为 `true`，提示人工确认输入是否误用。

## DSO 边界

三个 DSO 命令默认离线。`dso-audit --execute` 只读活动配置名；
`dso-configure --execute` 与 `dso-restore --execute` 仅在配置门、命令行门、
新鲜身份、原始回执和显式回滚 ACF 全部具备时进入固定 DesktopPlugin
事务。目标和回滚 ACF 必须在配置中绑定绝对路径及不同 SHA-256；连接前会
分别复制成 `exports.receipt_dir/dso_snapshots` 下用 `O_EXCL` 创建的只读
副本，HFSS 只读取副本，并在 vendor 调用前后复核副本哈希。事务只使用
`SetRegistryFromFile`、活动配置名 `GetRegistryString` 和
`SetRegistryString`；失败时导入回滚副本并恢复原活动名。

接口不能读回完整 active ACF 内容，因此成功回执只证明输入/副本哈希、
vendor 返回和活动配置名精确读回，不声称取得导入后完整 ACF 哈希。
FakeDesktop 回归是离线事务与防护测试，不等于本机已修改 DSO。

## 文档

- [技能入口与安全规则](SKILL.md)
- [配置合同与命令接口](references/配置合同与命令接口.md)
- [HFSS SBR+ 自动化建模与调试指南](references/HFSS_SBR自动化建模与调试指南.md)
- [HFSS 2026.1 接口与宿主边界](references/HFSS2026_1接口与宿主边界.md)
- [故障模式与回归防护](references/故障模式与回归防护.md)

## 离线验证

```powershell
python -B scripts/hfss_sbr.py selfcheck
python -B -m unittest discover -s scripts -p "test_hfss_sbr*.py" -v
```

发布验证还包括技能结构、Python/IronPython/PowerShell 静态检查、非法 NFD
拒绝、路径/身份/回执漂移、隐私与绝对路径扫描。以上均不启动 HFSS 求解。

## 许可证

[MIT License](LICENSE)

## 免责声明

本项目是独立开源工具，不隶属于 Ansys, Inc.，也不代表获得其认可、担保或
技术支持。Ansys、HFSS、AEDT 及相关名称和商标归各自权利人所有。实时功能
要求使用者具有合法的软件安装与许可证；仓库不包含 Ansys 二进制文件、帮助
文档副本、许可证材料或研究工程数据。
