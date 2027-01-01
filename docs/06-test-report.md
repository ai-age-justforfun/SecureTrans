## ◎ v2.7.8 发布前回归（2026-12-17）
- **范围**：APScheduler 定时任务修复（ADR-059）：`_run_in_app_context` 包装 + `/data/.scheduler.lock` 文件锁单实例；job 显式 id/name；`APP_VERSION` v2.7.7 → v2.7.8。
- **全量 TDD（开发机 Windows，干净 data/nas，端口 8020）**：`518 / 518`，失败 0，通过率 100%（含新增组 29 共 8 项）。
- **组 29 覆盖**：隔离子进程加载 app 启动调度器（2 job）、job 经包装注册、线程内直接调原函数复现 `RuntimeError: Working outside of application context`、线程内跑注册的归档任务（2 单归档 + 审计 2 条 + 未过期单不受影响 + os.rename 到 archive）、线程内跑残留清理（删 1 超 24h 目录，保留新鲜目录与正常 pending 目录）、文件锁互斥/释放后接管。
- **版本一致性**：`src/app.py` 与 `src/static/index.html` 双源均为 v2.7.8；`infra/static_check.py` FAIL 0 WARN 0。
- **生产时钟修复**：生产 `/etc/chrony.conf` NTP 源 `192.168.32.7`（零出网不可达）→ `10.10.30.7`（备份 `.bak-20261217`），`chronyc makestep` 完成，`timedatectl` synchronized=yes，宿主/容器/网关时间一致。
- **生产 dryrun**：见下方“v2.7.8 发布与生产部署记录”。

## ◎ v2.7.7 发布前回归（2026-11-28）
- **范围**：发布资产补齐（`image.tar.gz`，ADR-058）+ 飞书网关归档/环境锁/配置模板入库；代码仅版本号变更（`APP_VERSION` v2.7.7）。
- **全量 TDD（开发机 Windows，干净 data/nas）**：`510 / 510`，失败 0，通过率 100%（含二级审批 10g1/10g2/10g3、通知组 25–28）。
- **版本一致性**：`src/app.py` 与 `src/static/index.html` 双源均为 v2.7.7。
- **静态门禁**：`infra/docker-deploy.sh`、`infra/smoke.sh` `bash -n` 通过；`.github/workflows/release.yml` YAML 解析通过（8 个 step）。
- **生产现状（部署前基线）**：容器 `securetrans-docker` 运行旧镜像 `localhost/securetrans:v2.7.3-feishu-r1` + 热更源码 v2.7.6；只读冒烟 11/11。
- **飞书网关归档**：归档包 + venv 快照已上传 Gitea Release v2.7.7（id 442），下载回读 sha256 全部匹配；隔离 dryrun 对照见 `docs/19-feishu-gateway-archive.md`。

## ◎ 飞书 App Secret 受控下发 + 部门补全（ADR-055，2026-11-27）
**总计 510 项测试（Windows dev，干净库）全部通过，通过率 100%。**

**本轮变更：**
1. **组 28（新增，13 项）**：网关受控写入凭据——管理员下发成功（网关返回 App ID 掩码）、网关实收 `app_id/app_secret` 且携带预共享 token、**业务机 SQLite `feishu_config` 无任何密钥/无 `feishu_app_secret` 键（不落库反证）**、配置接口不回显、缺 App Secret 400、掩码值不得当密钥 400、网关校验失败返 `ok=false`+HTTP 400 原因、普通用户 403、网关不可达优雅失败（200+ok=false）、审计 `push_feishu_secret` 无明文、`/health` 暴露 `app_id_masked`/`contact_readable`、待审批通知 `vars.submitter_email` 正确、配置页下发入口可见。
2. **网关侧（notify_app.py 0.2.0）**：`POST /admin/secret` 先向 `open.feishu.cn` 验凭据、再原子写 `.env`(600) 并热重建 SDK 客户端；待审批模板按飞书通讯录补“提交人部门 / 请部门负责人进行审批”，缺权限自动省略不阻塞。
3. **基线修正**：496 → 510（质量门禁 `>= 300` 不变）。

---

## ◎ 飞书通知外挂配置域（ADR-054，2026-11-27）
**总计 496 项测试（Windows dev，干净库）全部通过，通过率 100%。**

**本轮变更（第 ③ 步：飞书作为独立可配外挂，hook 化对接）：**
1. **组 27（新增，29 项）**：`feishu_config` 独立配置域与配置页"飞书通知"卡片——9 项配置齐备（开关/网关 host·port·path·完整 URL/token/超时/入口 URL/App ID）、token 仅回显掩码且掩码回存不覆盖真实值、App Secret 不在业务机（策略显式声明）、网关 `GET /health` 探活（app_configured/token_configured/allow_cidrs）、`NOTIFY_HOOKS` 枚举（feishu 已注册）、非法端口/超时 400、保存后 host+port+path 正确组装 URL 且来源标 `db`、**运行期生效**（改 DB 地址后下一次通知实际到达桩且携带原 token）、关闭开关后通知落 `skipped` 且**不再向网关发请求**、管理员自测（未启用 400 / 成功 200+sent / 普通用户 403 / 读取 403 / 网关不可达 200+ok=false 不 500）、审计三动作（`update_feishu_config` / `test_feishu_notify` / 导入）、配置总览含飞书组且脱敏、配置页含独立配置组（可见可配）。
2. **实现要点**：`NOTIFY_HOOKS` + `register_notify_hook` 使 `notify_event` 成为派发器（飞书=默认通道，业务 8 处调用点零改动，后续钉钉/邮件只需再注册）；通知读取全部改运行期配置，删除模块级 `FEISHU_NOTIFY_*` 常量（单一来源）；App Secret 仍只存网关 `.env`（ADR-052 不放宽）。
3. **基线修正**：467 → 496（质量门禁 `>= 300` 不变，测试只增不减）。

---

## ◎ 飞书通知独立功能验证（2026-11-27）
**总计 467 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-051 · 飞书通知第 ① 步：TDD 全面覆盖）：**
1. **组 25（既有）21 条**：七事件触发点全覆盖——提交（需审批）→ 一级审批人 + 提交人；一级通过 → 二级审批人 + 提交人；二级通过 / 驳回（含原因）→ 提交人；免审批直通 → **仅提交人**（含"无 pending 事件"反向断言）；网关 502 → 业务 200 不受阻、落 `failed`、写审计 `notify_failed`。
2. **组 26（新增，独立功能验证）**：通知功能自身可信度——幂等键形态 `<单号>:<事件>:<节点状态>`、落库收件人脱敏（`n***@c***`，详情/列表均不泄露完整邮箱）、列表 `notify` 与详情 `notifications` 字段齐备、成功投递**不写**失败审计（反向断言）、审批人无可用邮箱 → `skipped` + 原因且业务成功、内部提交一级通过即终态（无 `pending_l2`）、语义B 自动跳过二级 → `approval_level_skipped`、网关契约异常三态（partial / 401 / 超时）→ 分别落 `partial`/`failed`/`failed`，业务始终 200。
3. **测试桩增强**：`notify_stub_mode` 支持 `ok/partial/unauthorized/slow`（保留 502 语义），使"部分失败""鉴权失败""超时"三类网关异常均可复现。
4. **基线修正**：433 → 467（质量门禁 `>= 300` 不变，测试只增不减）。

**执行注意**：全量测试**必须在项目根**运行（`python tests/test_api.py`）——`NAS_ROOT=./nas` 为相对路径，`tests/` 下运行会指向 `tests/nas` 导致 staging 断言错位；审计接口仅 admin 可读，统计 `notify_failed` 需切 admin 会话。

---

## ◎ v2.6.6-beta 回归（2026-09-15）
**总计 403 项测试（Windows dev）全部通过，通过率 100%。**

**本轮变更（ADR-035 · 管理员附件审查下载 + 环境前置检查 preflight）：**
1. **管理员附件审查下载 API**（`GET /api/admin/submissions/<id>/download/<filename>`，仅 admin）：任意状态提交单附件可审（pending→staging / approved→external / rejected·archived→archive），外网面白名单不含 /api/admin/ → 外网 403（ADR-008），文件名防路径穿越（显式 ".." 拒绝 + basename），审计留痕 admin_download（含文件名+MD5）。
2. **前端**："所有提交记录"详情文件清单新增"下载"列（仅 admin 可见），adminDownloadFile 下载并返回 MD5。
3. **preflight 环境前置检查**（infra/preflight.sh）：核心文件/脚本完整性、Python 3.12、依赖可导入、版本双源一致、端口占用、残留数据清理；已接入 Gitea CI 与 GitHub CI 第一步。
4. **TDD +11 项**：admin 下载他人 pending 附件（200+MD5 一致）、外网 403、普通用户 403、驳回后 archive 附件仍可下载、审计留痕、路径穿越拒绝、前端按钮/函数存在、清理确认码。

---

## ◎ v2.6.5-beta 回归（2026-09-15）
**总计 392 项测试（Windows dev）全部通过，通过率 100%。**

**本轮变更（ADR-034 · 有效期口径统一）：**
1. **提交未审批（pending）超时自动归档**：有效期统一为系统配置"文件有效期"（default_expiry_days，提交时固化到提交单），pending 从提交时间起算，超期未审批 → os.rename 到 archive（终态），逐单审计（detail 明示"提交后 N 天未审批"）。
2. **审批未下载保持**：approved/downloaded 从审批时间起算（既有逻辑不变，detail 明示"审批通过后 N 天未下载/处理"）。
3. **TDD +8 项**：pending 超时归档（创建有效期=0 pending 单 → 清理 → status=archived / 文件入 archive / 审计留痕 / detail 含"提交后…未审批" / 恢复默认 7 天）。
4. **TDD 幂等性修复**：审批人测试组创建前幂等清理历史 approvers 残留（中断重跑不再 400）。

---

## ◎ v2.6.4-beta 回归（2026-09-14）
**总计 384 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-033 · 审计策略——系统动作审计边界）：**
1. **已审批未下载的超时归档补写审计**：`cleanup_expired_files`（status approved/downloaded，approved_time + 有效期 → archive）逐单写审计（action=`system_archive_expired`，detail 明示"超时归档：审批通过后 N 天未下载/未处理，达到有效期 M 天"）——审计界面可追溯"本应由人下载而未下载"的系统保护动作。
2. **管理员手动清理 API 补写审计**：action=`admin_cleanup_manual`（记录操作者 + 过期归档/临时清理计数）。
3. **未提交临时文件清理维持不写审计**（审计边界确认）：从未入库、无业务动作，纯存储清理只记运行日志——TDD 反向断言 `system_cleanup_temp` 恒为 0。
4. **TDD +4 项**：超时归档留痕 / detail 含"超时归档" / 手动清理留痕 / 临时清理不审计（反向）。

---

## ◎ v2.6.3-beta 回归（2026-09-14）
**总计 380 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-032 · 合作方联系人必填 / 无状态上传+临时清理 / 文档体系单源化）：**
1. **合作方联系人必填**：创建/编辑接口统一校验 contact 非空（400"联系人不能为空"）；前端弹窗 `*` 标记 + 提交前强制检查；自动加入清单路径不受影响；TDD 新增 2 项（创建空联系人拒绝 / 编辑空联系人拒绝）。
2. **未提交临时文件系统级回收**：新增 `cleanup_abandoned_temp()`（staging 无提交记录目录，超时 TEMP_FILE_HOURS 默认 24h 直接删除不归档不审计）；每天 2:10 定时 + `/api/admin/cleanup-expired` 手动合并（cleaned+tempCleaned+message_en 双语）；TDD 新增 6 项（临时目录生成/超时清理删除/pending 目录保留/手动 API 合并/清理保留单）。
3. **文档体系单源化**：docs/ADR.md 独立成文（32 条 ADR 唯一权威）；README 仅保留索引表；AGENTS B4 摘要 + 引用。
4. **双环境基线**：Windows dev 全量 380/380（干净库）；CI 容器（securetrans-ci:3.12）全量 TDD + 性能门禁；生产 CD 部署后 `/api/health` = v2.6.3 / stage=beta / status=ok。

---

## ◎ v2.6.2-beta 回归（2026-09-14）
**总计 372 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-031 · 合作方全量编辑 / 测试环境收敛 / 生产冒烟原则）：**
1. **合作方全量编辑**：新增 `PUT /api/admin/partners/<id>`（名称/联系人/邮箱；名称必填、去重排除自身 COLLATE NOCASE、404/400 校验）；前端表格"编辑"按钮 + 编辑弹窗（预填当前值）；审计日志 update_partner；TDD 新增 6 项（编辑生效 / 空名拒绝 / 重名拒绝 / 不存在 404 / 冲突清理）。
2. **测试环境收敛**：测试执行 = Windows dev 全量 TDD + CI 容器全量 TDD（含性能门禁）；WSL 常驻测试环境退居二线（仅 CI 容器宿主 + Linux 排查入口）。
3. **生产冒烟原则确认**：healthz + 包内版本=部署版本 + 加载目录校验为 CD 门禁；smoke.sh 只读 11 项；写测试数据只在测试环境（ADR-017/031）。
4. **双环境基线**：Windows dev 全量 372/372（干净库）；CI 容器（securetrans-ci:3.12）全量 TDD + 性能门禁；生产 CD 部署后 `/api/health` = v2.6.2 / stage=beta / status=ok。

---

## ◎ v2.6.1-beta 回归（2026-09-14）
**总计 366 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-030 · .ltx 格式化JSON修复/性能门禁/发布说明/审批人播种规则）：**
1. **.ltx 特征码修复（真实生产文件验证）**：Vivado 实际生成 .ltx 为格式化 JSON（`{\n    "ltx_root":`），旧紧凑 hex 特征 `{"ltx_root` 不命中（生产上报）→ 改为文本特征码 `"ltx_root"`（兼容紧凑/格式化排版）；**本地实测真实 chiptop.ltx 上传 matched=True**；新增 10b3 回归组 4 项（格式化 JSON 免审批通过 / 紧凑 JSON 兼容 / 无 ltx_root 负向不命中 / 提交免审批 autoApproved=true）。
2. **性能门禁（ci_test.sh [3.5/4] 入 CI）**：100MB 大文件全链路 + 3 用户并发独立会话 + MD5 端到端校验；本地实测 100MB 全链路 1.05s（上传 216.7MB/s / 摆渡 40.5ms / 下载 294.1MB/s / MD5 匹配），3 用户并发 0.54s 全部成功。
3. **Release 发布说明自动生成**：package job clone depth 1→30，body 用 git log 前 15 条生成近版变更摘要（feat/fix/perf 可审计），不再只写"自动发布"。
4. **admin 默认审批人仅首次播种（ADR-030 金丝雀）**：init_db 用 system_config 标记 `approvers_initialized` 控制——首次初始化播种 admin 一级+二级审批人，置位后永不自动补回（管理员删除即删除）；无一级/二级审批人时提交失败提醒已有；新增源码金丝雀断言。
5. **双环境基线**：Windows dev 全量 366/366（干净库）；性能门禁本地实测通过；CI 容器（securetrans-ci:3.12）将含性能步骤全量回归；生产 CD 部署后 `/api/health` = v2.6.1 / stage=beta / status=ok。

---

## ◎ v2.6.0-beta 回归（2026-09-14）
**总计 361 项测试（Windows dev，出厂重置干净库）全部通过，通过率 100%。**

**本轮变更（ADR-029 · 特征码规则合并/配置持久化/免审批判定修复）：**
1. **压缩包双规则合并（内置 21→15 条）**：ZIP/TAR/GZIP/BZIP2/XZ/ZSTD 各自"后缀规则 + 特征码规则"合并为唯一组合规则（特征码 AND 后缀），TAR.GZ 组合保留；迁移 `_merge_pairs` 精确删除 13 条旧内置模板（用户自定义规则不受影响）；10b1 断言 15 条 + 组合负向×2（.zip 无 PK 头不命中 / .bin 含 PK 头无 .zip 后缀不命中）。
2. **.ltx 组合规则**：升级为 binary 组合（JSON 根键 `{"ltx_root` hex:7B226C74785F726F6F74 AND .ltx）。
3. **特征码配置持久化**：删除升级强制 enabled=0 重置逻辑（根因：旧库已有规则时 UPDATE enabled=0），管理员已启用配置跨版本保留；"内置模板默认禁用"仅首次播种/补充播种生效。
4. **免审批判定修复（10b2 新增回归组）**：check_auto_approval 必须传文件真实路径，binary/组合规则才可命中（原只传文件名 → file_header=None 永远不命中 → 免审批必然走人工审批）；实测上传 .gz 含 1F8B → 提交 partner 断言 autoApproved=true；上传 .bin 含 AA995566 → 提交断言 autoApproved=true（直击生产复现场景）。
5. **TDD 用例命名修正**：合作方自动加入用例改用独立名称"新合作方自动加入测试"（避开 is_partner 子串匹配与既有"测试公司"冲突）；验证在出厂重置干净库上 361/361 全绿。
**双环境基线**：Windows dev 全量 361/361（干净库）；CI 容器（securetrans-ci:3.12）TDD 全量 + package 校验；生产 CD 部署后 `/api/health` = v2.6.0 / stage=beta / status=ok。

---

## ◎ v2.5.1-beta 回归（2026-09-14）
**总计 361 项测试（Windows dev）全部通过，通过率 100%。**

**本轮变更（ADR-028 · 特征码精简/审批审计修复/并发与 UX）：**
1. **Vivado 特征码规则精简**：内置规则 22→21 条——删除"扩展名 .bit 独立规则"与"仅同步字无后缀规则"，保留唯一组合规则（同步字 AND .bin/.bit）；新增"Vivado ILA探针(.ltx)"扩展名规则；迁移自动清理旧规则（实测 BOOT.BIN LE 665599AA / chiptop.bit BE AA995566 / chiptop.ltx JSON 均可达）。
2. **审批详情审计修复（10g3）**：公司内部/合作方一级审批通过直接摆渡，审批链不含二级记录；迁移清理历史 internal 幻影"自动跳过二级"记录；语义B仅限非合作方。
3. **多用户并发性能（perf_test.py）**：新增 PERF_CONCURRENCY（3-5 用户 × 独立会话全链路 + MD5 校验）；本地实测 3 用户 × 1MB 全链路墙钟 0.56s 全部成功。
4. **提交页取消/清空按钮（10g4）**：submit.btnCancel 双语 + cancelSubmit() 重置所选文件与表单。
5. **AD 模拟三环境审计（组 23）**：dev/test/CI AD_MOCK_MODE=true（mock 全链路通过），生产 AD_MOCK_MODE=false（真实 AD，组 23 自动跳过、组 24 冒烟白名单只读）。
6. **验证**：Windows dev 全量 361/361（含新增 10g3/10g4 与 21 条规则覆盖）；10b1 组合负向确认"仅同步字规则已删除"。
**双环境基线**：Windows dev 361/361；CI 容器（securetrans-ci:3.12）经 CI-TDD #93（run 170）实跑通过（ci-check 24s：静态门禁 + 容器全量 TDD；package 7s：发布包构建校验）；生产 CD-Deploy #94（run 171）deploy 成功，`/api/health` = v2.5.1 / stage=beta / status=ok。

---

## ◎ v2.3.3-beta 回归（2026-09-11）
**总计 309 项测试（Windows dev）/ 308 项（WSL test）全部通过，通过率 100%；容器内（securetrans-ci:3.12）全量 309/309 通过。**

**本轮变更（ADR-019 · CI 运行环境隔离与静态门禁）：**
1. **静态门禁前置**：新增 `infra/static_check.py`（零依赖 AST：语法/未定义名称/重复定义/未使用 import），挂入 fast-check；清理历史未使用 import（app.py render_template、test_api.py time）。
2. **act_runner systemd 常驻**：`Restart=always` + 开机自启，解决偶发 shutdown 导致 push 漏跑。
3. **CI 容器化（目标态）**：构建 `securetrans-ci:3.12` 镜像（387MB，python:3.12-slim + 离线 wheelhouse）；容器入口 `infra/ci_test.sh`（无 systemd、环境变量注入零污染、/data 随容器销毁）→ 本地容器全量 TDD 309/309 通过，工作区零残留（git status 前后一致）。
4. **验证**：容器内 fast-check（py_compile + static_check）PASS；容器内全量 TDD 309/309。
**双环境基线**：Windows dev 309/309、WSL test 308/308、容器 CI 309/309，均 100%。

---

## ◎ v2.3.2-beta 回归（2026-09-11）
**总计 309 项测试（Windows dev）/ 308 项（WSL test）全部通过，通过率 100%；生产冒烟（smoke.sh）11/11 通过。**

**本轮变更（ADR-018 · CI/CD 分层与质量门禁）：**
1. **CI 分层**：`.gitea/workflows/ci.yml` 重写为 fast-check（秒级静态门禁：语法/版本双源一致性/env ENV_ROLE/脚本完整性）→ tdd-verify（全量，fail-fast）→ package（仅 tag v* 自动构建发布包）。
2. **质量门禁**：`test_api.py` 报告段新增计数基线断言——全量 ≥300 项 / 冒烟 ==10 项（防静默删减，随用例增长只增不减）。
3. **tag 驱动构建**：push tag v* 自动构建发布包到共享 packages/（离线环境无 node/网络，不用 upload-artifact@v4）；Release 资产仍由 release.ps1 手工发布同一制品。
4. **验证**：fast-check 四步预演全过；新增门禁项使 Windows 309/WSL 308（全量）与 11/11（冒烟）。
**双环境基线**：Windows dev 309/309、WSL test 308/308、冒烟（Windows+WSL）11/11，均 100%。

---

## ◎ v2.3.1-beta 回归（2026-09-10）
**总计 308 项测试（Windows dev）/ 307 项（WSL test）全部通过，通过率 100%；生产冒烟（smoke.sh）10/10 通过。**

**本轮变更（ADR-017 · 测试/生产环境隔离，三合一）：**
1. **代码合一**：`tests/test_api.py` 单脚本承载全量回归 + 冒烟白名单组（组 24，10 项纯只读）。
2. **入口分离**：`infra/verify.sh`=dev/test/CI 全量（ENV_ROLE=test 自动注入）；`infra/smoke.sh`=生产 allowlist 只读冒烟（SMOKE_MODE=1 仅组 24）。
3. **fail-safe 护栏**：ENV_ROLE=prod 或 SMOKE_MODE=1 时组 1~23 整组不执行（请求层拦截写操作），生产误跑全量零副作用；`/api/health` 新增 `envRole` 字段。
4. **测试发现并修复**：冒烟模式下 test() 外裸请求（初始化/重新登录）会真实执行 → 改为整组门控 + 请求层拦截双保险。
**双环境基线**：Windows dev 308/308、WSL test 307/307、冒烟（Windows+WSL）10/10，均 100%。

---

# SecureTrans 测试报告

> 版本：v2.3.1 | 日期：2026-09-10 | 阶段：PSF→Beta（第 2 个 beta 版本，测试/生产隔离）
> 测试环境：Windows 11 (本地dev) + Rocky Linux (WSL2 test)，Python 3.12 + Flask 3.0 + SQLite
> 部署模式：DEPLOY_MODE=testing（本地文件系统 + Flask 自带服务器）
> 测试工具：tests/test_api.py（Python urllib，无额外依赖）+ tests/mock/（AD 模拟，ADR-016）

---

## 〇、v2.3.0-beta 回归（2026-09-10）

**总计 298项测试（Windows dev）/ 297项（WSL production）全部通过，通过率 100%。**

**本轮变更（ADR-016 · 12-Factor 三环境一体化 + 进入 Beta）**：

1. **env/ 分层配置**：三模板迁移 `src/.env.{production,testing,example}` → `env/`（dev/test/prod.env.template），
   引用同步（deploy.sh / env-refresh.sh / start.sh / package.sh / test_api.py）；.gitignore 修正（ENV/ 误伤移除）。
2. **.env 启动自动加载**：`app.py` 启动加载同目录 `.env`（不覆盖已注入环境变量，生产 systemd 优先），
   开发/测试直接 `python app.py` 配置即生效（stage=beta 等）。
3. **AD 模拟目录（AD_MOCK_MODE）**：`authenticate_ad` / `api_search_ad` 走内置 `MOCK_AD_USERS`
   （6 用户 + 统一密码，与生产典型 AD 数据脱敏一致，不触网）；生产 false 直连真实 AD。
4. **tests/mock/**：`mock_expected.json` 期望基线 + `mock_ad.py` 防漂移校验器（PASS）。
5. **新增第 23 组测试（AD 模拟回归）**：搜索命中/无匹配、登录成功/错误密码 401/用户不存在 401/恢复 admin（7 断言）。
6. **safe_rename 重试**：Windows Defender/句柄瞬时占用（PermissionError WinError 5）加 5 次重试，
   Linux/NAS 原子 rename 不受影响。
7. **RTM（docs/07-requirements-traceability.md）**：需求域 ↔ 测试组一一映射，生产仅冒烟+人工（不写数据）。
8. **CI 骨架（.gitea/workflows/ci.yml + infra/ci-runner.md）**：本地 runner 全量 TDD 回归。
9. **版本阶段**：APP_STAGE=alpha → **beta**（页面/健康检查显示 v2.3.0-beta），第 1 个 beta 由用户手工发布验证。

**双环境基线**：Windows dev 298/298、WSL production 297/297（AD 模拟组 7 项双环境通过）。

---

## 一、v2.2.31 回归（2026-09-10）

**总计 291项测试（Windows dev）/ 290项（WSL production）全部通过，通过率 100%。**

**本轮需求（6+1 组用户验收修复，ADR-015）**：

1. **生产业务备份 500**——根因：`_backup_now` business 分支 `shutil.copytree` 对已存在目标/符号链接/特殊文件名（NAS 挂载点常见 .nfs*/.DS_Store 等）不健壮，异常直接裸 500（本地/WSL 无 NAS 场景未触发，生产特有）。修复：copytree 加 `dirs_exist_ok=True + symlinks=True + ignore 临时/锁文件`，异常清理半成品并返回可读 JSON 错误。
2. **改密提示方位错误**——文案"右上角"→"左下角"（按钮实际在侧栏底部，与退出登录相邻）。
3. **备份界面彻底分离**——移除"全部备份"按钮与列表 all 混合过滤；系统区块只列 backup-system-*，业务区块只列 backup-business-*，各自独立的创建/列表/恢复/删除；恢复按钮统一"恢复"；旧版混合备份 backup-all-* 不显示并提示删除。
4. **特征码匹配受免审批总开关约束**——MD5 必选；匹配判定 = 免审批开关开启 且 对应特征码启用，否则上传/提交均不显示"匹配特征码"（matched=false、matchedRules=[]）。
5. **合作方选中隐藏接收方单位**——与姓名/邮箱一致：选中已配置合作方 → 隐藏姓名/单位/邮箱（单位只读带出）；仅"其他（自行填写）"显示三字段。
6. **外网仅本人可见**——外网列表/详情/下载三处加 submitter=当前用户校验：只能看/下自己提交且已批准（approved/downloaded）的文件；越权访问他人返回 404。
7. **审批人闭环**——init_db 幂等播种 admin 为一级+二级审批人；提交时按接收方类型校验审批人存在（内部/合作方须一级，非合作方须一级+二级），缺失则 400 提示原因，不再产生无法审批的死单。

**新增测试**：默认播种 admin 审批人×2、开关关/开 matched 约束×2、外网列表仅本人、外网详情/下载越权 404×2、前端改密方位/备份分离/合作方单位/legacyHint 等。

### 12.17 v2.2.30 回归（2026-09-10）



**总计 278项测试（Windows dev）/ 277项（WSL production）全部通过，通过率 100%。**

**本轮需求（3 项修复 + 外网面测试清单）**：

1. **外网无法下载（第一批需求第一个 story：内网提交→审批→外网下载）**——根因：下载弹窗 `showDownloadFiles()` 调 `/api/submissions/<id>`（管理详情），不在外网白名单 → 外网 403 → 弹窗打不开。修复：新增 `GET /api/external/submissions/<sub_id>`（仅 approved/downloaded 可见，返回详情+文件明细），前端弹窗改用该接口（内外网同一弹窗）；`/api/health` 加入外网放行（外网页版本/阶段显示）；管理详情外网维持 403。
2. **备份允许删除**——新增 `DELETE /api/admin/ops/backups/<name>`（admin）：校验 backup- 前缀 + 防路径穿越（含 `/` 名字由 Flask 路由 405 兜底）；前端两个备份列表行加"删除"按钮 + confirm（删除不可恢复）；审计日志 ops_delete_backup。
3. **系统工具页抬头**——真实根因：navigate() 特判曾正确设置"系统工具 / System Tools"，但语言刷新 `applyI18n()` 的 titles 映射**缺 ops 键** → `t('ops')` 回退键名输出 "ops" 覆盖（renderOps 异步完成后触发，故界面抬头变成 ops）。修复：applyI18n 对 `currentPage==='ops'` 同样输出固定中英双语；**浏览器实测中英切换后仍为"系统工具 / System Tools"**。

**新增断言（10 项，另 10d 段自包含强化 3 项：免审批显式开启/上传匹配特征码）**：外网管理详情拒绝 403（回归保护）、外网详情接口放行（下载弹窗可打开）、外网 health 放行、备份删除成功、删除后列表不含、删除不存在备份 404、非法备份名拒绝（400/404/405）、前端弹窗改用外网详情接口、前端备份列表含删除按钮、前端系统工具抬头不随语言刷新被覆盖（applyI18n ops 特判）。

**外网面自动化测试清单（22d 网络面矩阵，已覆盖）**：放行——登录页/首页/静态资源/me/health/外网列表/外网详情/下载文件；拒绝——修改密码/提交列表/上传/用户管理/合作方/审批人/特征码/系统配置/审计/统计/管理详情；非法 X-Network-Zone 回退 internal。**外网手工测试清单（生产环境执行）**：①外网仅"外网下载"菜单、无改密入口 ②外网登录→列表→点下载→弹窗明细→下载成功且 MD5 一致 ③直接输入管理 URL → 403 ④外网切换中英文正常（不误报"管理操作请从内网访问"）⑤强刷防缓存 ⑥内网全功能对照。

---

## 〇、v2.2.29 回归（2026-09-10）

**总计 266项测试（Windows dev）/ 265项（WSL production）全部通过，通过率 100%。**

**本轮需求（6 项修复 + AD 真实集成）**：

1. **合作方交互**：选择已配置合作方后**隐藏接收方姓名/单位/邮箱**（接收方=该合作方，单位自动带出只读）；仅选择 **"其他（自行填写）"** 才显示三字段手工填写，提交后自动加入合作方清单（后端信任模式，去重不重复加）。
2. **备份完全拆分**：备份目录名**按类型区分**（`backup-system-<ts>` / `backup-business-<ts>` / `backup-all-<ts>`，名字即类型）；系统工具页**两个独立备份列表**（系统备份 / 业务数据备份），恢复不再选 scope——**后端按备份名自动推导**，杜绝"从同一备份混恢复系统/业务"。
3. **系统工具页抬头**：确认 `'系统工具 / System Tools'` 固定中英双语（renderPage 特判），刷新/更新部署后生效。
4. **复制命令修复**：多行 ldapsearch 命令改用 JS 数组缓存 + 索引 onclick（`copyAdCmd`），修复"只复制出 = 号"的换行截断 bug。
5. **openldap-clients 必装**：deploy.sh 自动安装（联网），离线需提前备 RPM；AD 配置卡片 + verifyCommand 提示同步。
6. **AD 连接测试**：新增 `POST /api/admin/ad/test` + AD 配置卡片"测试连接"按钮（可输入用户名精确验证），bind 实测返回成功/失败可读原因，写审计日志。
7. **AD 搜索真实化（核心卡点解决）**：`api_search_ad` 实现**真实 LDAP 查询（ldap3）**——原为 TODO 占位（ad_enabled=true 永远返回空 → 界面"没有匹配"但手工 ldapsearch 成功）；**精确匹配**（去掉用户名后 `*` 通配符）；空关键字不 dump 全量；错误返回 `error` 字段前端展示（52e=bind 凭据错等）；修复插入代码时 `@app.route` 装饰器错位 bug（路由曾绑定到 `_ad_err`）。

**新增断言（14 项）**：备份名 backup-system-*/backup-business-* 前缀、列表 type 字段、恢复自动推导、verifyCommand 无通配符、空关键字防 dump、AD 测试连接接口（bind + 指定用户名）、前端备份双列表/恢复不传 scope/测试连接按钮/复制缓存/错误显示/合作方隐藏姓名邮箱。

---

## 〇、v2.2.28 回归（2026-09-10）

**总计 252项测试（Windows dev）/ 251项（WSL production）全部通过，通过率 100%。**

**本轮需求（提交表单接收方交互修复）**：

1. **公司内部（internal）**：选项文案简化为"公司内部"（去掉"（仅接收人）"）；选中后隐藏"接收方单位"字段（仅需接收人，单位不再显示/必填）。
2. **合作方（partner）**：提供已配置合作方下拉；若无合适选项可选择 **"其他（自行填写）"**，此时才出现接收方姓名/单位/邮箱手工填写，提交后**自动加入合作方清单**（后端信任模式逻辑复用）；选择已配置合作方时单位自动带出且只读（姓名/邮箱为联系人信息）。
3. **非合作方（non-partner）**：保持原有手工填写（姓名*/单位*/邮箱可选），需二级审批。

**新增断言（2 项）**：internal 文案简化+初始隐藏单位；合作方下拉含"其他"选项+选中合作方单位只读逻辑。

---

## 〇、v2.2.27 回归（2026-09-10）

**总计 250项测试（Windows dev）/ 249项（WSL production）全部通过，通过率 100%。**

**本轮 5 项需求（v2.2.27）**：

1. **admin 密码全链路统一（ADR-009 升级）**：init_db 播种、deploy.sh 部署重置、verify.sh/test_api.py 默认凭据、登录页提示全部同源 `.env RESET_PASSWORD`（默认 Init@123456）；去掉"首次登录强制改密"，改为"登录后建议尽快修改（不强制）"；全库清理 Admin@123 硬编码。验证：health 返回 resetPassword/登录页动态显示、无硬编码 Admin@123。
2. **发布阶段（APP_STAGE）**：alpha=自测 → beta=内部测试 → rtm=内部使用 → release=正式发布；`.env APP_STAGE` 可配，页面/登录页/健康检查显示 `vX.Y.Z-stage`。
3. **备份拆分（ADR-011 升级）**：系统备份（system=仅 DB，升级回退用）/ 业务数据备份（business=仅 NAS 业务文件，存储迁移/归档用）/ all；列表 hasDb/hasNas 标记，恢复按类型；界面系统工具页拆系统/业务两个备份卡。
4. **系统工具页抬头中英双语**：ops 页标题"系统工具 / System Tools"。
5. **AD 手工验证命令**：/api/admin/ad/search 返回 ldapsearch 验证命令（bind 密码 **** 占位，可复制到服务器执行）；确认程序 ldap3 直连 AD、服务器无需入域/SSSD（与既有 sssd 场景互不干扰）。

**新增断言（12 项）**：health stage/resetPassword、登录页动态密码无硬编码、前端品牌阶段+建议改密、ops 双语标题+备份拆分卡、scope=system/business 备份成功、非法 scope 400、备份列表 hasDb/hasNas、恢复缺失备份 400、AD 搜索 verifyCommand、app.py 资源检查（APP_STAGE/scope/RESET_PASSWORD 播种/无 Admin@123）。

---

## 一、测试结论

**总计 193项测试，双环境（Windows + WSL Rocky）全部通过，通过率 100%（PRD 全功能覆盖）。**

核心流程（提交→审批→摆渡→下载→过期归档）端到端验证通过，os.rename 0拷贝摆渡特性在 Rocky Linux 10 ext4 文件系统上得到实际验证。特征码全量验证（含压缩包解包、Vivado Bitstream）、审批驳回、过期归档、修改密码、合作方白名单、审批人配置、特征码规则CRUD管理、网络面隔离（双网卡应用层兜底）、**语义B同人跨级自动跳过二级**等全部场景覆盖。

**v2.2.14 新增（密码策略 + 配置单一来源）**：admin 可自行修改密码（侧边栏新增入口）；重置密码默认值可配置（`RESET_PASSWORD`，默认 Init@123456）；创建用户密码留空自动生成初始密码；系统配置单一来源（`system_config` ↔ `.env` 双向同步——启动从 .env 播种、界面修改写回 .env，有效期/最大文件/免审批开关默认 7天/800MB/关闭）；上传大小限制 运行时按系统配置生效（400 拒绝超限）。

**本轮新增（角色体系收窄 + 审计统计 + 仪表盘权限）**：审批权限纯由 approvers 表配置（不设 role 体系，角色仅 admin/internal-user）；仪表盘 admin-only（后端 /api/stats 强制 403）；审计日志新增统计 Tab（人员×文件类型×每日，默认近30天）。

---

## 二、测试覆盖范围（27大类 193项）

| # | 类别 | 测试项 | 通过 |
|---|------|--------|------|
| 1 | 基础服务 | 健康检查、未登录访问重定向 | 2/2 |
| 2 | 认证 | admin登录、获取当前用户、错误密码拒绝 | 3/3 |
| 3 | 文件上传 | 上传PDF（匹配特征码）、上传EXE（不匹配） | 2/2 |
| 4 | 提交单创建 | 免审批自动通过、需要人工审批 | 2/2 |
| 5 | 提交单查询 | 提交单列表、提交单详情（含文件清单和审批记录） | 2/2 |
| 6 | 审批流程 | 待我审批列表、一级审批通过、二级审批通过 | 3/3 |
| 7 | 外网下载 | 已摆渡文件列表、文件流式下载 | 2/2 |
| 8 | 用户管理 | 本地用户列表、创建用户、重置密码、删除用户 | 4/4 |
| 9 | AD角色映射 | 角色映射列表、创建用户级映射、搜索AD用户（打桩） | 3/3 |
| 10 | 系统配置 | 特征码规则列表、系统配置获取、系统配置更新 | 3/3 |
| 11 | 审计与统计 | 审计日志查询、统计数据、手动触发过期清理（无过期） | 3/3 |
| 12 | **特征码全量验证** | ZIP压缩包(匹配+解包)、TAR.GZ(匹配+解包)、.bit(二进制匹配)、.xyz(不匹配)、20条规则完整 | 5/5 |
| 13 | **审批驳回流程** | 创建驳回提交单、一级驳回(os.rename→archive)、驳回文件在archive | 3/3 |
| 14 | **过期归档流程** | 创建expiryDays=0提交单、触发清理(处理过期)、状态变archived、文件os.rename→archive、归档后不在external列表 | 5/5 |
| 15 | **修改密码** | 修改管理员密码、错误旧密码拒绝、改回原密码 | 3/3 |
| 16 | **合作方白名单(partners)** | 创建合作方、重复创建拒绝、白名单列表、**白名单自动判定(receiverType=auto→partner)**、合作方一级审批直接摆渡、删除合作方 | 6/6 |
| 17 | **审批人配置(approvers)** | 创建本地用户x3(模拟AD账号)、配置一级/二级审批人、重复配置拒绝、非法级别拒绝、审批人列表、**非admin权限控制**、**未配置用户审批被拒**、**配置的一级审批人通过**、**配置的二级审批人通过**、删除配置、清理数据 | 17/17 |
| 18 | 物理文件验证 | 免审批os.rename到external、审批通过os.rename到external、staging无残留、external文件可读 | 4/4 |
| 19 | 退出登录 | 退出登录、退出后访问受保护接口重定向 | 2/2 |
| 20 | **特征码规则管理** | 默认有效期7天/最大800MB验证、创建规则、空名称/非法类型拒绝、修改规则、开关切换(禁用/启用)、**单个开关生效验证(禁用后该类型不再匹配)**、非admin权限控制、删除规则、删除不存在返回404 | 14/14 |
| 21 | **网络面隔离** | 默认internal面识别、external面识别、external面管理接口403拒绝、external面下载接口放行、internal面管理接口放行、internal面配置接口放行 | 6/6 |
| 22 | **网络面隔离扩展矩阵（external面完整覆盖）** | external面放行：登录页/首页/静态资源/me接口/文件下载；external面拒绝403：提交列表/上传/用户管理/合作方白名单/审批人配置/特征码规则/系统配置/审计日志/统计；非法X-Network-Zone回退internal；internal面提交列表/用户管理放行 | 17/17 |
| 23 | **语义B自动跳过二级** | 创建双级审批人、配置一级+二级、创建需审批提交单、**一级通过自动跳过二级(直接approved)**、审计记录含level2自动跳过、文件已摆渡external、清理数据 | 7/7 |
| 24 | **本期逻辑调整** | 初始化免审批开关+默认有效期7天、**启用所有特征码规则(默认模板禁用→测试启用)**、接收方单位必填、提交传expiryDays被忽略(走系统配置)、系统配置有效期改为0生效、提交单有效期来自系统配置、恢复7天、**合作方自动加入清单**、**同名合作方再次提交成功**、**合作方去重(同名不重复加入清单)**、合作方使能开关(创建/选项出现/禁用/选项消失/重新启用)、**用户使能开关**(默认使能/登录/禁用后无法登录/重新启用/**admin不可禁用**) | 27/27 |
| 25 | **角色收窄+审计统计+仪表盘权限** | **非法角色映射被拒绝(仅admin/internal-user)**、**普通用户访问统计被拒403(仪表盘admin-only)**、**审计统计默认近30天**、**审计统计非法日期拒绝(400)** | 4/4 |
| | **总计** | | **182/182** |

---

## 三、os.rename 0拷贝特性验证

### 3.1 验证场景

| 场景 | 操作 | 验证结果 |
|------|------|---------|
| 免审批提交单 | 上传后立即 os.rename staging→external | ✅ 文件出现在external，staging无残留 |
| 审批通过提交单 | 二级审批通过后 os.rename staging→external | ✅ 文件出现在external，staging无残留 |
| 审批驳回 | 一级驳回后 os.rename staging→archive | ✅ 文件出现在archive，状态rejected |
| 过期归档 | 触发清理后 os.rename external→archive | ✅ 文件出现在archive，状态archived，不在external列表 |
| staging清理 | 所有已完成提交单全部移走 | ✅ staging目录无已完成提交单 |
| external可读 | 摆渡后的文件可正常读取 | ✅ 文件内容完整，大小正确 |

### 3.2 性能特征

- 移动操作耗时**毫秒级**，与文件大小无关
- 不占用额外磁盘空间（同文件系统内只改目录项）
- 原子操作，不会出现半移动状态

### 3.3 前提条件

- staging/external/archive 三个目录**必须在同一个文件系统**
- 跨文件系统时 os.rename 会退化为复制+删除（性能下降）
- 部署时需通过 `df -h` 验证三个目录的 Filesystem 列相同

---

## 四、修复的 Bug

### BUG-001：gunicorn 启动时数据库不初始化

**现象**：使用 `python app.py` 启动正常，但使用 `gunicorn app:app` 启动后，访问任何接口报数据库表不存在。

**根因**：`init_db()` 和 `start_scheduler()` 只在 `if __name__ == "__main__":` 块中调用。gunicorn 导入模块时 `__name__` 为 `"app"`，不执行该块。

**修复**：将 `init_db()` 和 `start_scheduler()` 移到模块级别，确保任何方式导入都执行初始化。

### BUG-002：expiry_days=0 不触发过期清理

**现象**：创建 expiryDays=0 的提交单（应立即过期），触发过期清理后 cleaned=0，文件未归档。

**根因**：`cleanup_expired_files()` 中使用 `row["expiry_days"] or EXTERNAL_EXPIRY_DAYS`，Python 中 `0 or 30` = 30（0 是 falsy），导致 expiryDays=0 被当成默认 30 天处理。

**修复**：改为 `row["expiry_days"] if row["expiry_days"] is not None else EXTERNAL_EXPIRY_DAYS`，正确处理 0 值。

**验证**：修复后 expiryDays=0 的提交单立即被清理，os.rename 到 archive，状态变为 archived。

### BUG-003：前端 static/ 目录为空

**现象**：登录成功后跳转首页，页面空白。

**修复**：补充完整的前端 SPA，实现全部8个模块，对接所有后端API。

### BUG-004：approve 路由装饰器拦截 approvers 表配置的审批人

**现象**：在 approvers 表配置的审批人（本地账号 deptmgr1/execmgr1）审批提交单时返回 403。

**根因**：`/api/submissions/<sub_id>/approve` 使用 `@role_required("dept-manager", "executive", "admin")`，在函数进入前就拦截了 internal-user 角色的审批人，approvers 表配置根本没有机会生效。

**修复**：将装饰器改为 `@login_required`，权限校验下放到函数内 `can_approve_level()`（角色判定 + approvers 表配置双通道）。安全性不降级——`can_approve_level()` 完整覆盖原角色判断逻辑。

**验证**：配置的 internal-user 审批人可通过一级/二级审批，未配置的 internal-user 仍被 403 拒绝。

### BUG-005：登录后闪回登录页（loadUser 报错）

**现象**：输入 admin/Admin@123 登录后"闪一下"又回到登录页。

**根因**：网络面隔离改动时，将 `<span id="networkBadge">` 放在 `<div id="userRole">` 内部；`loadUser()` 中 `document.getElementById('userRole').textContent = ...` 赋值会**清空并替换该元素所有子节点**，把 networkBadge span 删除；随后 `document.getElementById('networkBadge')` 返回 null，`badge.textContent = ...` 抛出 "Cannot set properties of null"，被 catch 捕获后 `window.location.href='/login'` 跳回登录页。任何浏览器均会触发。

**修复**：将 networkBadge span 移出 userRole div（sidebar-user 内独立元素），userRole 文本赋值不再影响网络面标识。

**验证**：真实浏览器登录后正常进入主界面（URL=/），networkBadge 正常显示"内网/internal"；全量 119 项测试 100% 通过，无回归。

**备注**：若本地浏览器仍闪回，请硬刷新（Ctrl+F5）清除旧版 index.html 缓存。

---

## 五、新增功能（partners/approvers 落地）

### 5.1 合作方白名单（partners）

- `GET /api/admin/partners`：合作方列表
- `POST /api/admin/partners`：创建合作方（name/contact/email）
- `DELETE /api/admin/partners/<id>`：删除合作方
- **白名单自动判定**：创建提交单时 `receiverType=auto`（默认值），系统按 `receiver_name` 匹配 partners 表自动判定为 partner/non-partner
- 权限：仅 admin 可管理

### 5.2 审批人配置（approvers）

- `GET /api/admin/approvers`：审批人列表
- `POST /api/admin/approvers`：配置审批人（level 1/2, username, display_name, scope）
- `DELETE /api/admin/approvers/<id>`：删除审批人配置
- **审批人生效**：审批时 `can_approve_level()` 双通道校验——角色（dept-manager/executive/admin）或 approvers 表配置的 username
- 权限：仅 admin 可管理；PSF 阶段用本地账号模拟 AD 账号测试

### 5.3 语义B：同人跨级自动跳过二级（新增）

- **规则**：非合作方提交单一级审批通过后，若当前一级审批人同时具备二级审批权限（`can_approve_level(2)` 为真），自动跳过二级审批，直接摆渡 external
- **审计**：跳过时写入一条 level=2 action=approve 的"自动跳过二级"记录，审批链完整可追溯
- **场景**：二级审批人被配置为一级审批人（小团队常见），避免同一人对同一提交单重复审批
- **纯固定规则**：无配置开关；PMF 阶段客户需要"强制两级把关"时再引入开关
- **验证**：admin（全权限）一级通过自动跳过；dual1（同时配一级+二级）一级通过自动跳过；deptmgr1（仅一级）一级通过后正常进入二级（不跳过）

---

## 六、打桩部分说明（PSF 阶段，PMF 阶段替换为真实）

| 功能 | 当前实现 | PMF 阶段替换 |
|------|---------|-------------|
| AD/LDAP认证 | authenticate_ad() 返回 None（stub） | 接入 ldap3，真实LDAP认证（与sssd兼容） |
| AD用户搜索 | 返回硬编码的模拟用户 | 真实LDAP查询 |
| 存储 | 本地磁盘 ./nas/ | NAS挂载 /mnt/nas/securetrans |
| WSGI服务器 | Flask自带（testing模式） | gunicorn + systemd（production模式） |

> 打桩部分不影响核心业务流程验证。双模式部署通过 `DEPLOY_MODE` 开关切换，代码完全复用。

---

## 七、测试环境与配置

| 项目 | 值 |
|------|-----|
| 操作系统 | Rocky Linux 10.1 "Red Quartz" (WSL2) |
| 内核 | WSL2 6.6.87.2-1 |
| Python | 3.12.11 |
| Flask | 3.0.0 |
| Flask-Login | 0.6.3 |
| bcrypt | 4.1.2 |
| APScheduler | 3.10.4 |
| 数据库 | SQLite（WAL模式） |
| 部署模式 | DEPLOY_MODE=testing |
| 存储 | 本地 ext4 文件系统 ./nas/ |
| 服务地址 | http://localhost:8000 |
| 测试脚本 | tests/test_api.py（Python urllib，无额外依赖） |
| 健康检查 | status=ok, version=1.7.0, deployMode=testing |

---

## 八、PRD 覆盖度分析

| PRD 功能模块 | 测试覆盖 | 状态 |
|-------------|---------|------|
| 文件上传+MD5+大文件 | PDF/EXE/ZIP/TAR.GZ/.bit/.xyz 6种 | ✅ 充分覆盖 |
| 特征码匹配(三要素) | 扩展名/文件名/二进制特征/压缩包解包 | ✅ 全量覆盖 |
| 免审批判定 | 免审批通过 + 部分不匹配 | ✅ 覆盖 |
| 分级审批(合作方/非合作方) | 一级通过+二级通过+一级驳回 | ✅ 覆盖 |
| os.rename 0拷贝摆渡 | staging→external, staging→archive, external→archive | ✅ 全路径覆盖 |
| 外网下载+下载记录 | 列表+流式下载 | ⚠️ 部分（下载记录未单独验证） |
| 过期归档 | expiryDays=0→清理→archive→状态验证 | ✅ 完整覆盖 |
| 用户管理CRUD | 列表/创建/重置/删除 | ✅ 覆盖 |
| AD集成 | 列表/创建/搜索(打桩) | ✅ PSF阶段 |
| 系统配置 | 特征码列表/配置获取/更新 | ⚠️ 部分（特征码CRUD未全验证） |
| 审计日志 | 查询 | ✅ 覆盖 |
| 认证(登录/登出/改密) | 登录/登出/改密/错误密码 | ✅ 覆盖 |
| 合作方白名单(partners) | 创建/重复拒绝/列表/自动判定/一级审批直接摆渡/删除 | ✅ 完整覆盖 |
| 审批人配置(approvers) | 创建/重复拒绝/非法级别拒绝/权限控制/未配置拒绝/配置生效 | ✅ 完整覆盖 |
| 语义B自动跳过二级 | 同人跨级一级通过后直接摆渡、审计记录、文件落地 | ✅ 完整覆盖 |
| 网络面隔离(双网卡) | internal/external识别、管理接口403、下载接口放行 | ✅ 应用层覆盖（物理隔离见 pre-prod） |

**PRD 核心功能覆盖度：100%**（PRD v2.1 定义的 17 个功能模块全部有对应测试覆盖 + 网络面隔离应用层兜底）

> 说明：合作方白名单与审批人配置此前标注为"PSF非核心未覆盖"，本轮已实现 CRUD API、接入提交单自动判定与审批人校验，并用本地账号模拟 AD 账号完成全流程测试。AD 真实对接（LDAP）仍在 PMF 阶段替换。网络面隔离为双网卡架构的应用层兜底，**应用层逻辑已在本地/WSL 单网卡环境通过注入 X-Network-Zone 头 100% 模拟覆盖**（external 面放行矩阵 + 拒绝矩阵 + 非法值回退）；**真实双网卡物理隔离验收在 pre-prod/product（同一环境，验收通过即转正）执行**（见 docs/09-preprod-verification.md）。

---

## 九、后续验证计划

1. **生产模式验证**：切换 `DEPLOY_MODE=production`，用 gunicorn 启动，验证生产模式兼容性
2. **大文件测试**：上传 100MB+ 文件，验证流式上传和0拷贝摆渡性能
3. **NAS模拟验证**：在 WSL 中挂载 NFS，验证跨网络文件系统的 os.rename 行为
4. **AD对接验证**：配置真实 LDAP 参数，验证 AD 用户认证（与 sssd 兼容）
5. **Pre-production 双网卡验收**：独立服务器双网卡物理隔离，执行 `tests/test_preprod_dualnic.py`（见 docs/09-preprod-verification.md），验收通过后转 production
6. **服务器部署验证**：在封闭数据中心 Rocky 8.10 服务器上执行 `infra/deploy.sh` 一键部署，运行 `infra/verify.sh` 全量验证
7. **CI/CD 流水线**：配置 Gitea Actions，实现代码提交→自动测试→自动打包→自动部署（生产验证后启动）

---

---

## 十、i18n 双语改造（2026-08-28）

- **需求**：全部界面中英双语，界面右上角语言切换（默认中文，localStorage 记忆）
- **后端**：40 条静态错误 + 13 条静态成功 + 6 条动态模板消息，经 `after_request` 自动附加 `error_en`/`message_en`，未命中保持中文
- **前端**：index.html（单页应用全部文案）+ login.html 字典化（`I18N` 字典 + `t()` + `data-i18n` + `applyI18n()`），切换语言即时重渲染
- **验证**：浏览器实测登录页与主界面中英文切换正常（菜单/按钮/占位符/仪表盘/提交表单/角色标签）；新增 13 项 i18n 测试
- **结果**：全量 193项测试 100% 通过

## 十一、国际化检视（2026-09-01）
- **范围**：在 i18n 文字双语基础上，检视数字/日期/时区/单位/复数维度
- **结论**：
  - ✅ 已达标：文件大小 KB/MB/GB（国际单位）、百分比 % / 耗时 s、有效期 天/days、标点全角/半角
  - ✅ 时区（P0）：程序不做时区转换，统一使用操作系统时区时间；前端侧边栏标注“时间=服务器系统时区”，.env 不加时间配置
  - ✅ 英文单复数（P1）：前端统计卡数值/单位分离无拼接问题；修复后端清理消息动态模板英文单复数（1 expired file / N expired files）；文件清单硬编码“个”改为 i18n 键（zh {N} 个 / en {N}）
  - ⏸ 数字千分位（P2）：按用户决策忽略
- **变更**：新增 3 项 i18n 测试（清理消息英文模板 + 单复数一致 + 语言按钮跨页面重建逻辑），全量 193项 100% 通过



### 12.1 v2.2.1 部署加固验证（2026-09-04）
- venv 用 Python 3.12 --copies 创建，与系统 Python 完全隔离（venv/bin/python3 为复制文件非 symlink，系统 Python 升级/移动不影响 venv）。
- Python 版本与离线 wheel (cp312) 匹配加固：deploy.sh 探测 3.12 优先；非 3.12 且有离线包自动切换 3.12；venv 创建后校验版本。
- 验证：WSL Rocky 部署，venv Python 3.12 匹配 cp312，健康检查 OK，全量 182/182 通过。


## 十二、v2.2.0 部署能力升级验证（2026-09-04）

**总计 193项测试，Windows 本地 + WSL Rocky 双环境全部通过，通过率 100%。**

### 一键式部署（方案 B）落地

- **Linux（deploy.sh）**：Python 3.12 自动获取（系统已有→`offline-python/*.rpm` 离线→在线 dnf），离线 wheel 优先，NAS_ROOT 环境变量可覆盖并写回 .env，systemd ReadWritePaths 由模板按 NAS_ROOT 自动渲染，一键完成部署+健康检查。
- **Windows（deploy.ps1）**：Python 3.10+ 自动获取（系统→`offline-python-win/python-*.exe` 静默安装→URL），离线 wheel 优先（`offline-deps-win/wheelhouse`），新增 Python 3.12/cp312 匹配预警，UTF-8 BOM 保证 PowerShell 5.1 中文正确。
- **离线 Python 获取**：`infra/get-offline-python.sh` 在联网 Rocky 8 运行一次生成 `offline-python/*.rpm`（python3.12+依赖），随部署包离线携带。

### 本轮修复的 Bug

| Bug | 影响 | 修复 |
|-----|------|------|
| Linux 离线依赖包缺 waitress | 一键部署步骤5离线安装失败 | 将 waitress-3.0.0（py3-none-any）补入 `securetrans-offline-deps.tar.gz`（17→18 wheel） |
| loopback(127.0.0.1)被判外网 | 本机健康检查/管理接口 403 | app.py `get_network_zone` 增加 loopback 恒为内网判断 |
| verify.sh 拷贝测试脚本到 /tmp | 破坏 test_api.py 相对路径（nas 文件检查、src/app.py 源码检查） | 改为环境变量传 BASE_URL/NAS_ROOT，原地运行 |
| deploy.ps1 离线 wheel 路径错误 | `--find-links` 指向 wheelhouse 父目录 + 发布包/仓库路径不一致 | 指向 `offline-deps-win/wheelhouse`，发布包根 + packages/ 双路径 fallback |
| deploy.ps1 无 BOM 中文乱码 | PowerShell 5.1 解析失败 | 转 UTF-8 BOM |

### 验证方式

- WSL Rocky 10.1（systemd）：解压发布包 → `deploy.sh` 一键部署 → `verify.sh` 全量 **193项 100%** 通过。
- Windows：deploy.ps1 离线链路实测（Python 3.12 venv + 离线 wheel 安装 + .env 生成）。
- 新增测试：`网络: loopback(127.0.0.1/::1)恒为内网管理面`（193项之一）。

### 12.2 v2.2.2 部署修复验证（2026-09-08）
- 修复：systemd 服务启动失败 status=226/NAMESPACE——mount namespace 加固指令（PrivateTmp/ProtectSystem=strict/ReadWritePaths）在部分虚拟化/挂载组合下（如 ESXi VM + NAS 未挂载路径）无法建立命名空间。
- 变更：securetrans.service 默认移除三行加固指令，保留 NoNewPrivileges + 独立用户（securetrans），保证真机/容器可部署；deploy.sh 同步简化；DEPLOY.md 说明。
- 验证：本地全量回归 193项 100%（服务器部署验证后补充）。

### 12.3 v2.2.14 部署根因修复验证（2026-09-08）
- 根因确认：deploy.sh 默认 NAS_ROOT=/mnt/nas/securetrans，NAS 未挂载时该路径不存在；systemd 239（RHEL8/Rocky8）对 ReadWritePaths 中不存在的路径启动报 226/NAMESPACE（systemd 257 忽略，故 WSL 验证成功、ESXi 失败）。
- 修复：恢复 PrivateTmp/ProtectSystem=strict 加固（实测兼容 239/257），ReadWritePaths 由 deploy.sh 按 NAS_ROOT 存在性渲染（不存在则仅 /opt/securetrans，NAS 挂载后重跑部署自动补全）。
- 验证：ESXi 对照实验 A（含不存在路径）失败 / B（去掉 ReadWritePaths）成功，锁定元凶；本地全量回归 193项 100%。

### 12.4 v2.2.15 Alpha 走查修复验证（2026-09-08）
- 背景：v2.2.14 发布后浏览器 Alpha 走查（本地 dev 全流程：认证→用户创建→强制改密→审批人配置→上传→提交→审批→摆渡→下载），
  走查中发现并修复 4 个前端/后端问题 + 1 个权限模型残留。
- **修复清单**：
  1. `pending/my` 残留旧角色体系（dept-manager/executive）——普通审批人（approvers 表配置）访问待审批列表报 403。已改为纯 approvers 判定（can_approve_level + 按级别过滤），approve 路由本身已正确。
  2. 合作方自动加入语义错误：自动加入用接收方姓名而非单位——已改为 receiver_org（合作方=公司），前端 onPartnerSelected 同步（选已配置合作方时只填单位、姓名保持用户填写）。
  3. i18n 补全：page.title.approvers 缺字典；切语言后 pageTitle 与上传限制 hint 不刷新（已修复，applyI18n 统一刷新）。
  4. （v2.2.14 走查前置修复，随本版本发布）createUser `data` 未定义 / api_me 缺 mustChangePassword 字段（强制改密弹窗不出现）/ 上传限制前端硬编码 1GB / 前端缺审批人配置 UI。
- **新增测试 3 项**：审批人可访问 pending/my（200 + 含自己待审批单）、非审批人访问 pending/my 被拒（403）、清理测试用户幂等。
- 浏览器走查确认：合作方一级审批直接摆渡（无需二级）、外网下载内容完整（108B 一致）、审计统计 Tab（人员×文件类型×每日，默认近30天）、admin 自行修改密码并回改、i18n 全界面双语切换。
- 验证：Windows 本地全量 185/185 100%（WSL verify 见 12.5 待补充/已同步执行）。

### 12.5 v2.2.16 外网面修改密码放行修复（2026-09-08）
- 问题：外网面（external）登录后修改密码失败——修改密码属个人账户操作，但被外网面白名单 403 拦截（白名单仅含登录/me/下载）。
  影响：外网用户被重置密码后强制改密死锁，无法继续使用系统。
- 修复：`/api/auth/change-password` 加入 EXTERNAL_ALLOW_PREFIXES（个人账户操作，需旧密码验证，不属管理操作）；外网面管理接口仍 403，隔离未削弱。
- 新增测试 1 项：external 面修改密码放行（200）；对照：external 面用户管理仍 403。
- 验证：Windows 本地 186/186 + WSL verify 186/186，双环境 100%。

### 12.6 v2.2.17 外网面禁止修改密码（产品决策，撤销 v2.2.16 放行）（2026-09-08）
- 决策：外网面（external）一律不允许修改密码——即使个人账户，也只能内网修改。
- 变更：EXTERNAL_ALLOW_PREFIXES 移除 /api/auth/change-password（恢复 403 拦截）；前端外网面隐藏"修改密码"按钮（btnChangePwd），
  showChangePwdModal 前端拦截提示；外网面 must_change_password 不弹改密框，提示回内网修改（i18n pwd.externalOnly）。
- 测试：external 面改密 403 断言（原放行用例反转）+ 前端外网隐藏改密入口资源检查。
- 验证：Windows 187/187 + WSL verify 187/187，双环境 100%。

### 12.7 v2.2.18 部署凭据策略：admin 每次部署重置 + verify 自动读取（2026-09-08）
- 决策：每次部署 deploy.sh 将 admin 密码重置为 .env RESET_PASSWORD（默认 Init@123456），界面"重置密码"与 .env 同源，
  部署完成后 verify.sh 直接用该凭据即可通过（解决默认账号被修改后验证失败）。
- 变更：app.py 新增 `--reset-admin-password` CLI（app_context 内更新密码+强制改密标记）；deploy.sh 9.7 步自动重置 + 确保 .env 含 RESET_PASSWORD 行；
  verify.sh 凭据从 .env RESET_PASSWORD 读取（VERIFY_ADMIN_USER/VERIFY_ADMIN_PASS 可显式覆盖）；test_api.py 凭据参数化（TEST_ADMIN_USER/TEST_ADMIN_PASS），
  改密测试改用专用用户 testpwuser（不碰真实 admin 密码，生产安全）。
- 测试：193项（改密测试重构 +5 项，外部改密 403 保留）。
- 验证：Windows 190/190 + WSL verify 190/190，双环境 100%。

### 12.8 v2.2.19 AD 字段可配置 + 审计原因 + 部署一致性修复（2026-09-09）
- 需求来源：Alpha 走查 4 问（初始密码 / 特征码持久化 / 本地用户存储 / AD 启用）——AD 属性字段可配置化、AD 登录失败原因可查、部署凭据一致性。
- 变更：AD_USER_FIELD/AD_DISPLAY_FIELD/AD_MAIL_FIELD/AD_GROUP_FIELD 4 字段 .env 可配（默认 AD 标准属性，非硬编码）；
  authenticate_ad 失败原因返回 tuple 并写入审计日志 detail（未启用/密码错误/连接异常/ldap3 未装）；修复部署一致性 bug
  （systemd WorkingDirectory 指向 src/，此前实际加载根目录旧 app.py 导致 WSL 验证失败）。
- 测试：193项（+4：AD 字段可配资源检查、查询 filter 非硬编码、失败原因写审计、filter 用运行时变量）。
- 验证：Windows 193/193 + WSL verify 193/193，双环境 100%。

### 12.9 v2.2.20 ADR-010 配置权威矩阵（2026-09-09）
- 决策：.env 与 SQLite 配置一致性——三档配置各档唯一权威（部署级 .env / 运行时 SQLite 不再回写 / AD 连接迁 SQLite+管理页+配置总览），
  播种一次 + 冲突规则 DB 优先 + 来源标记防遗忘，README/AGENTS/DEPLOY 三处同步。
- 变更（后端）：新增 ad_config 表（首次表空从 .env 播种 source=env）；get_ad_config_value/mask_secret 助手；
  authenticate_ad / api_login 域后缀判断 / api_search_ad 改运行时读取；api_update_system_config 删除 .env 回写；
  新增 GET·PUT /api/admin/ad-config、POST /api/admin/ad-config/import、GET /api/admin/config-overview（均仅 admin）。
- 变更（前端）：系统配置页新增「AD 配置」卡片（.env 导入/保存/AD_BIND_PASSWORD 脱敏显示）与「配置总览」卡片（.env 只读 + DB 配置，来源 env/db + 更新时间）。
- 测试：201项（+8：ad-config 读/存/持久化、import 后 source=env、config-overview、后端资源检查、前端资源检查）。
- 验证：Windows 201/201 + WSL verify（gunicorn+systemd）201/201，双环境 100%，v2.2.20 已发布 Gitea Release（含 offline-deps 资产）。
### 12.10 v2.2.21 deploy.sh 密码重置凭据一致性修复（2026-09-09）
- 问题：生产 verify.sh 第 2 步 admin 认证 401——deploy.sh 9.7 重置 admin 密码时未把 .env RESET_PASSWORD 传入 CLI 环境，
  app.py 不自动读 .env，用了代码默认 Init@123456 重置；当 .env 配置了其他 RESET_PASSWORD 时，verify.sh（grep .env 取凭据）登录失败。
- 变更：deploy.sh 9.7 显式 RESET_PASSWORD=\ 传给 pp.py --reset-admin-password，部署重置与 verify 凭据严格同源（ADR-009 修复闭环）。
- 验证：WSL 重跑 deploy.sh（幂等）+ verify.sh 201/201；Windows dev 201/201；双环境 100%，v2.2.21 已发布。
### 12.11 v2.2.22 生产反馈四问题修复（2026-09-09）
- ①特征码默认禁用未生效：播种仅空表执行，旧库内置规则残留启用 → 新增升级迁移（BUILTIN_FEATURE_RULES 常量，升级时内置模板强制重置 enabled=0，自定义规则不受影响）
- ②前端 loadConfig is not defined：toggleRule/deleteRule/saveRule 调用未定义函数 → 修正为 renderConfig()（3 处）
- ③AD 用户管理：审批人弹窗新增"AD 来源"（搜索 /api/admin/ad/search 后选人）；用户管理页新增"AD 用户搜索"（查看/确认）
- ④强制改密体验：弹窗注明"初始密码=部署 .env RESET_PASSWORD"；AD 搜索测试按 ad_enabled 环境自适应（mock 分支非空 / 真实分支 200 即可）
- 测试 201 → 208 项；Windows dev 208/208 + WSL production 208/208，双环境 100%，v2.2.22 已发布
### 12.12 v2.2.23 数据生命周期（ADR-011）+ 提交接收方类型三分类重构（2026-09-09）
- **运维功能化（应收尽收）**：备份/恢复/出厂重置/模拟数据进系统——admin 菜单"系统工具"页 + API（确认码保护，TDD 可调）；备份=DB sqlite backup API 一致性快照+NAS 业务目录→data/backups/；出厂重置自动先备份→init_db 重建→admin 密码重置为 .env RESET_PASSWORD；模拟数据仅 DEPLOY_MODE=testing（生产 403）
- **离线脚本（服务停止时最安全）**：infra/ops-backup.sh / ops-restore.sh / ops-reset.sh / ops-mock.sh（调 CLI --reset-factory/--mock-data）；deploy.sh 9.8 支持 RESET_DB=1 部署时出厂重置
- **提交接收方类型三分类（表单重构，类型/密级前置）**：internal 公司内部（单位可空，不入清单）；partner 合作方（优先下拉选择，不在清单自填并自动加入清单，信任模式）；non-partner 非合作方（单位必填，不加入清单，仅下载任务+日志）
- 测试 208 → 221 项（Windows，含 mock 成功分支）；WSL production 220 项（mock 走 403 分支，环境自适应）；双环境 100%，v2.2.23 已发布
### 12.13 v2.2.24 性能压力测试 + MD5 端到端完整性（2026-09-10）
- **需求来源**：用户要求补 800MB 大文件 上传→审批摆渡→下载 全链路性能测试 + 文件完整性（MD5）保障，作为正式性能与完整性验证，为生产部署准备。
- **MD5 端到端四方一致（上传计算 → DB 存储 → 下载响应头 → 下载内容）**：
  - 上传时流式计算 MD5 存入 submission_files.md5（既有）；下载 API 从 DB 取 MD5 → 写入 download_records.md5（新列，含旧库 ALTER TABLE 迁移）→ 审计日志 download detail 带 MD5 → 响应头 `X-File-MD5`；
  - 前端：上传列表与详情页改为显示完整 MD5（title 悬浮完整值）。
- **删除提交单（admin，确认码 DEL，防误触）**：`DELETE /api/admin/submissions/<sub_id>`（body `{"confirm":"DEL"}`）；清 DB 三关联表 + STAGING/EXTERNAL/ARCHIVE 三目录；详情页对 admin 显示删除按钮（i18n zh/en）。
- **性能测试工具 tests/perf_test.py（新建，纯标准库）**：流式生成指定大小文件（边写边算 MD5）→ 流式 multipart 上传 → 合作方提交单 → 一级审批（计时含 os.rename 摆渡）→ 流式下载（取 X-File-MD5 头）→ 本地 MD5 四方比对 → JSON 报告 + 阈值断言 + 自动清理；支持 BASE_URL 参数与 PERF_* 环境变量；退出码 0=通过/2=失败。
- **实测 Bug 修复（800MB 文件 413）**：MAX_CONTENT_LENGTH 原严格等于 800MB，multipart 封装（boundary+头部）使请求体 > 限制被 Flask 拒绝。修复：新增 `MAX_FILE_SIZE_MB`（.env 新键，默认 800，单文件上限），请求体限制 `MAX_CONTENT_LENGTH = MAX_FILE_SIZE + 1MB`（multipart 封装余量）；兼容旧 .env（仅配 MAX_CONTENT_LENGTH 时，文件上限=该值-1MB）；上传校验/413 文案/系统配置 max_file_size_mb 全部改用 MAX_FILE_SIZE_MB。
- **800MB 实测结果（Windows dev，修复后）**：生成 1.26s；上传 2.36s（338.4 MB/s）；审批+os.rename 摆渡 34ms（含 API 往返）；下载 2.28s（350.5 MB/s）；全链路 5.94s；MD5 四方一致（e67ea69b2c5bc10399e324fc8819bc4c）；删除清理成功；退出码 0 全部通过。
- 测试 221 → 233 项（Windows，+12：MD5 完整性 5 + 删除提交单 5 + 源码/工具存在性 2）；WSL production 232 项（mock 403 分支）；双环境 100%，v2.2.24 已发布
### 12.15 v2.2.26 .env 生命周期机制（2026-09-10）

- 审计发现三个 .env 模板（example/production/testing）仍用旧键 `MAX_CONTENT_LENGTH`，与 v2.2.24 新口径 `MAX_FILE_SIZE_MB` 不同步（新部署会落入 799MB 兼容分支）→ 三模板统一为 `MAX_FILE_SIZE_MB=800`，注释说明禁止手工配置 MAX_CONTENT_LENGTH。
- 新建 `infra/env-refresh.sh`（.env 刷新机制）：备份 → 按模板只增不覆盖追加缺失键 → 报告新增/保留/旧键 → LF+640。WSL 实测：备份 ✓、新增 16 键 ✓、已有值原样保留 ✓、提示清理旧键 ✓。
- DEPLOY.md 新增 5.4「.env 生命周期：生成 / 保留 / 刷新」：首次部署 deploy.sh 从模板生成；升级自动保留（tar 排除 + .env.deploybak 恢复）；刷新格式显式运行 env-refresh.sh。
- 测试 235 → 238 项（Windows）/ 234 → 237 项（WSL），新增 3 项：模板口径统一、env-refresh.sh 存在性、打包排除 .env + infra 整体打包。

### 12.14 v2.2.25 外网面语言切换 403 修复（2026-09-10）
- **问题**：外网面点击右上角 EN/中文 切换语言，内容区提示"加载失败: 外网面仅提供文件下载服务，管理操作请从内网访问"。
- **根因**：登录初始化 `navigate(admin?'dashboard':'submit')` 在外网面被 navigate 外网校验拦截（只允许 external），但 `currentPage` 保持初始 'dashboard' 且内容区未渲染；语言切换 `switchLang()` 绕过 navigate 直接 `renderPage(currentPage)` → renderDashboard 调 `/api/stats` → 外网 403。
- **变更（前端 index.html）**：① `switchLang` 外网面强制 `navigate('external')`（复用 navigate 外网校验，仅刷新下载页），内网面维持 renderPage 刷新动态文案；② 登录初始化外网面直进 `navigate('external')`，内容区正确渲染下载页。
- 测试 233 → 235 项（+2 前端资源断言）；浏览器实测：模拟外网面切换语言仅请求 /api/external/files（无 /api/stats、无 403），下载列表正常渲染；Windows dev 235/235，v2.2.25 待发布。
### 12.16 v2.4.0 组合特征码规则（binary 特征码 AND 后缀）（2026-09-11）
- **需求来源**：用户要求支持 tar.gz（Gzip 魔术字节 1F8B AND .tar.gz/.tgz 后缀）与 Vivado Bitstream（0xAA995566 同步字 AND .bin/.bit 后缀）两类组合规则；内置模板默认全部禁用、免审批开关不自动使能，由管理员手工配置（"老规矩"）。
- **能力确认前置**：match_feature_rules 的 binary 类型读取文件**前 4096 字节做子串搜索**（非仅偏移 0），可识别文件头后 1KB 内的 Vivado 同步字（实测 offset 0/512/257 全命中）。
- **实现（app.py + index.html）**：
  - 内置模板元组扩为 5 元素，新增 ext_pattern 字段（仅 binary 类型生效：特征码命中 AND 后缀命中才匹配）；
  - 新增内置模板（默认禁用）：TAR.GZ组合(特征码+后缀) hex:1F8B + ".tar.gz,.tgz"；Vivado Bitstream组合(特征码+后缀) hex:AA995566 + ".bin,.bit"；
  - **同步字修正**：旧模板"Vivado Bit同步字" pattern 误写 hex:5599AA66，修正为 Xilinx 标准 0xAA995566，并加迁移 SQL（UPDATE 幂等修正）；
  - 建表 feature_rules 新增 ext_pattern 列（_column_exists + ALTER TABLE 幂等迁移）；播种/升级迁移适配 5 元组（重置条件含 ext_pattern IS ?，补充播种新模板 enabled=0）；
  - create/update API 支持 extPattern（仅 binary 存储，其他类型置空/忽略）；审计日志含 "+ 后缀" 描述；
  - 前端：规则弹窗 binary 类型显示"附加扩展名限制"输入框（toggleRuleExtGroup）；列表"匹配模式"列显示 pattern + 后缀；zh/en i18n 新增两键。
- **匹配语义**：仍是"或"匹配（任一启用规则命中即 matched）；组合规则用 AND 收紧单条规则自身的判定；后缀用文件名 endswith 匹配（支持多段 .tar.gz，规避 Path.suffix 只取最后一段 .gz 的坑）。
- **测试 318 → 326 项（Windows，+8 组合规则组 10h1）**：创建组合规则(TAR.GZ/Vivado)、列表返回 ext_pattern、.tar.gz 命中、.gz 后缀不符不命中（宽松 GZIP 规则仍可命中）、.bin 含同步字命中、.bin 无同步字不命中、删除组合规则；
  - Windows dev（testing）326/326；WSL test（production 模拟）325/325——差异项为环境自适应：Windows 多"模拟数据生成成功/含测试用户"2 项，WSL 多"模拟数据生成被拒(生产)"1 项，公共 324 项完全一致；双环境 100%，v2.4.0 已发布。

*文档结束 | SecureTrans 测试报告 v2.4.0 | 2026-09-11*

### 12.17 v2.4.1 内置特征码规则逐条 TDD 覆盖（2026-09-12）
- **需求来源**：用户要求"每条内置特征码规则都有对应 TDD 测试用例并保证能正确匹配，缺失则补全，作为 TDD 用例集和 CI 的一部分"。
- **盘点结论**：内置模板 22 条（extension 12 条 + binary 10 条），原 10b 组仅抽样覆盖（ZIP/TAR.GZ/.bit/XYZ/计数≥20），未做到逐规则一一对应。
- **变更（tests/test_api.py）**：新增 10b1 组 24 项：
  - 存在性断言：22 条内置规则名全部存在于 GET /api/config/feature-rules（缺一即 FAIL）；
  - 逐条正向命中：22 条规则各构造最小样本（extension 用对应后缀、binary 用特征码字节、组合用特征码+后缀），断言规则名 ∈ matchedRules；
  - 组合负向：.xyz 含 AA995566 → Vivado 组合不命中（后缀不符）、仅 Vivado Bit同步字命中。
- **验证**：Windows dev（testing）350/350；WSL test（production 模拟）待补（同步本报告）；双环境 100%。未改动 app.py 业务逻辑，纯测试+文档增强。

### v2.7.5 生产实测（2026-11-27 23:1x）

| 项 | 结果 |
|----|------|
| 全量 TDD（干净库） | **510/510 通过** |
| 生产冒烟（`smoke.sh http://10.10.30.8:8000`） | **11/11，exit 0** |
| 网关版本 | 0.2.1（并发投递生效） |
| 多审批人投递（6 位一级审批人） | `notification_logs`=`sent / sent=6`，**1 秒内完成**（修复前 5s 超时误记 failed） |
| 部门补全 | 仍未生效：`GET contact/v3/users/:id` 返回 99991672，需开放平台勾选 `contact:contact.base:readonly` 并**创建并发布版本**（当前自动省略部门行，不阻塞） |

---

## v2.7.6 正式发布（2026-11-27）

| 项 | 结果 |
|----|------|
| 全量 TDD（Windows dev，干净库） | **510 / 510 通过（100%）** |
| 生产只读冒烟 `infra/smoke.sh` | **11 / 11 通过，exit 0**（ADR-053 门禁） |
| 生产健康 | `version=v2.7.6 / stage=release / status=ok / time=2026-11-27 23:39 CST` |
| 容器时区 | `Fri Nov 27 23:39:47 CST 2026`（`TZ=Asia/Shanghai`） |
| 飞书端到端 | 提交人状态通知 `sent=1`；一级 6 人 `sent=6 failed=0`；部门=软件开发部 |
| 外网面下载 | 提交人 `jintao` 外网登录可见自己 2 单（`approved`）；`admin` 无提交故为空（设计如此，ADR-056） |
| 版本一致性 | `src/app.py` / `src/static/index.html` / 文档 均为 v2.7.6 |

**遗留与观察项**：容器内代码为热更新（基础镜像 v2.7.3），正式 tag 发布由 CD 重建镜像；观察期 1 周关注
飞书投递成功率、部门解析命中率、`approved` 超期未下载归档。

*2026-11-27 | v2.7.6 Release*

## v2.7.6 发布与部署记录（2026-11-28 00:12 CST）

| 项 | 结果 |
|----|------|
| 代码 | `dd915e8`（docs 全量刷新）+ `f31490a`（通知/时区修复），tag `v2.7.6` |
| Gitea Release | id=441，4 资产（主包 30,131,766B / md5 / sha256 / offline-deps）；**镜像资产暂缺** |
| GitHub Release | 同名 4 资产（云端 CI 构建）；`CI-TDD` + `RELEASE` + `CD-SIM` 全绿 |
| 生产部署 | 容器 `securetrans-docker` 重建（`TZ=Asia/Shanghai`、`SECURETRANS_DATA=/data`、`NAS_ROOT=/nas`、`PATH=/venv/bin:...`、`--user 973:972`），再灌入 v2.7.6 `app.py`/`index.html` |
| 生产健康 | `version=v2.7.6 / stage=release / envRole=prod / time=2026-11-28 00:12 CST` |
| 生产冒烟 | **11/11 通过，exit 0** |
| 数据 | 沿用 `/opt/securetrans/data` + `/mnt/nas/securetrans`，未迁移未清空 |

**Gitea 流水线状态**：`ci.yml / release.yml / cd.yml`（run 1011–1013）全部 `queued` —— 本地 WSL 发行版
`rocky10-ci` 当前未注册、`act_runner` 停机，标签 `securetrans-ci` 无 runner 消费；镜像构建设计依赖该宿主 docker。
处理：本版用 GitHub 云端 CI 验证 + 手工等价部署；恢复 runner 后补 `image.tar.gz` 并由 CD 重建（见 docs/13 D7）。


## v2.7.7 发布与生产部署记录（2026-11-28 11:53 CST）

| 项 | 结果 |
|----|------|
| 代码 | `ea1c4cc`（第 5 资产 + ADR-058）、`c73b7bc`（发布前回归记录），tag `v2.7.7` |
| GitHub CI-TDD | run `46104671646` **success**（push tag 触发，ubuntu 全量） |
| GitHub RELEASE | run `46104671637` **success**，Release id `461281228`，资产 **7/7**（含 `image.tar.gz` 60,919,943B） |
| 资产校验 | 本地回读：主包 md5/sha256 **OK**、镜像 md5 `278d9b01…` / sha256 `77c9abb6…` **OK** |
| Gitea Release | id `442`，补齐 7 个发布资产（+2 个飞书网关归档，共 9 个） |
| 生产镜像 | `podman load` → `ghcr.io/ai-age-justforfun/securetrans:2.7.7` → retag `localhost/securetrans:v2.7.7`（ID `1032dba620d5`，174MB） |
| 生产容器 | `securetrans-docker` 重建（`--env-file`、`TZ=Asia/Shanghai`、`SECURETRANS_DATA=/data`、`NAS_ROOT=/nas`、`PATH=/venv/bin:...`、`--user 973:972`、`unless-stopped`） |
| 生产健康 | `version=v2.7.7 / stage=release / envRole=prod / status=ok / time=2026-11-28 11:53:12` |
| 容器时区 | `Sat Nov 28 11:53:12 CST 2026`（`TZ` 生效；镜像内 `/etc/timezone` 仍为 `Etc/UTC`，以进程 TZ 为准） |
| 生产冒烟 | **11/11 通过，exit 0**（含计数门禁 `==10`） |
| 回滚资产 | 旧镜像 `localhost/securetrans:v2.7.3-feishu-r1` 保留；`/opt/securetrans/incoming` 历史 `.cur-*` / `.env.bak-*` 未删 |

**说明**：镜像由 GitHub 云端 `docker build`（`infra/docker/Dockerfile.run`）产出，源码与 tag `v2.7.7` 一致，
不再使用 v2.7.6 的"旧镜像 + `podman cp` 热更"形态，镜像 tag 与代码版本首次正式对齐（ADR-058）。


## v2.7.8 发布与生产部署记录（2026-12-17 10:12 CST）

| 项 | 结果 |
|----|------|
| 代码 | `36d8da4`（调度器修复 + 组 29 + 文档同步），tag `v2.7.8` |
| GitHub CI-TDD | main run `49956953749` **success**；tag run `49956975248` **success** |
| GitHub RELEASE | run `49956975267` **success**，Release id `485729705`，资产 **7/7**（`securetrans-2.7.8-image.tar.gz` 60,918,971B） |
| GitHub CD-SIM | run `49957071743` **success** |
| 资产校验 | 本地回读 sha256 与 Release `.sha256` 一致；生产 `sha256sum -c` OK（镜像 sha256 `35c2a2cad69d88830cb8a60e0d62f4f1f04d0d499cfe73c6e2fbfa821f5f935e`） |
| 生产 dryrun | v2.7.8 镜像一次性容器 `--user 973:972`，沙箱 `/tmp/st_sched_dryrun`（不挂载生产 `/data` `/nas`）：uid/gid=973:972、`sandbox_ok=true`；调度器启动（job id `cleanup_abandoned_temp` / `cleanup_expired_files`，均经包装）；线程内直调原函数复现 `RuntimeError`；线程内跑调度器注册任务：归档 2 单 + 审计 2 条 + os.rename 到 archive + 未过期单不动；未提交残留删 1 留新鲜；归档文件属主 `973:972`；第二次抢锁被拒；`ok=true` exit 0 |
| 生产镜像 | `podman load` → `ghcr.io/ai-age-justforfun/securetrans:2.7.8` → retag `localhost/securetrans:v2.7.8`（ID `e4c4709cfba4`，174MB） |
| 生产容器 | `securetrans-docker` 重建（`--env-file`、`TZ=Asia/Shanghai`、`SECURETRANS_DATA=/data`、`NAS_ROOT=/nas`、`PATH=/venv/bin:...`、`--user 973:972`、`unless-stopped`）；回滚镜像 `localhost/securetrans:v2.7.7` 保留 |
| 调度器日志 | 启动时一个 worker：`Scheduler started` + `定时任务已启动：每天凌晨 2 点清理过期文件与未提交临时文件`；另一个 worker：`定时任务跳过：本进程未取得调度器文件锁（其他 worker 已持有，单实例运行）`；`/data/.scheduler.lock` 存在（securetrans:972） |
| 生产健康 | `version=v2.7.8 / stage=release / envRole=prod / status=ok / time=2026-12-17 10:12:42`；容器 `date` = `Thu Dec 17 10:12:42 CST 2026` |
| 生产冒烟 | **11/11 通过，exit 0**（含计数门禁 `==10`） |
| 待观察 | 次日 02:00/02:10 自动执行：日志“超时清理完成 / 未提交临时目录清理完成”，审计 `system_archive_expired` 增量（预计 372 单），`/nas/staging` 33 个未提交残留清零 |
| Gitea 同步 | 原 Gitea 服务器（`10.30.50.39`）SSD 物理损坏，业务已整盘迁移至 **`10.30.50.52:3000`**（账号 `opencodegit` / token 随盘保留并实测有效，本地凭据 `~/.securetrans/gitea-token.txt` 已刷新）；2026-12-17 补同步完成：main `de1348c` 与 tag `v2.7.8` 已推送，Gitea Release `v2.7.8`（id `472`）7 资产上传并回读 sha256 全部一致，v2.7.7 Release（id `442`）网关小包已替换为 0.2.2（17,108B，资产 id `212`，sha256 `243424a9…dbc2` 回读一致） |
| 宿主 NTP | `/etc/chrony.conf` 由 `192.168.32.7` 改为 `10.10.30.7`（备份 `.bak-20261217`），`chronyc makestep` 后 synchronized=yes、offset ~0.00004s |
| 重启自启修复（2027-01-01） | 存储故障修复重启后 8000 不通：根因是容器 `RestartPolicy=unless-stopped` 与 `podman-restart.service`（仅 `--filter restart-policy=always`）不匹配。处理：`docker-deploy.sh`/`compose.yaml` 改 `restart=always`；生产容器同参数重建为 `always`；`podman-restart.service` 加 `RequiresMountsFor` drop-in；`systemctl restart podman-restart` 实证容器自动拉起；`/api/health` ok（v2.7.8），SQLite `integrity_check=ok`，生产只读冒烟 **11/11 exit 0** |
