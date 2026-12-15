# 配置和运行

下文的 HOME 指 setup_radar.py 输出的 home 数据目录，RID 指批次号，FILE 指实际报告路径。脚本从安装目录调用，配置、去重台账和报告保存在 HOME 下。脚本默认使用本机日期。

## 期刊管理

```sh
python scripts/setup_radar.py
python scripts/manage_journals.py list --json
python scripts/manage_journals.py enable "Safety Science"
python scripts/manage_journals.py add --name "Nature" --issn 0028-0836
python scripts/manage_journals.py disable 0028-0836
python scripts/manage_journals.py remove "Nature"
python scripts/manage_journals.py validate
```

上面是独立示例。清单行格式为 `刊名 | ISSN, ISSN`，注释以 # 开头。只写名称时会联网解析，请核实同名期刊。研究兴趣用于撰写阶段，作者只匹配所追踪期刊内的论文。直接编辑 HOME/config 下的三个 Markdown 文件即可。若宿主只能访问当前工作区，提前指定固定的私有数据路径，避免每次换目录重新初始化。

## 检索和回放

离线试用时运行 `python scripts/orchestrator.py prepare --from-papers assets/demo-papers.json`。这是虚构的单篇示例，生成报告时标明“模拟演示”，只做本地校验，脚本会拒绝提交和投递。快照结构见 [demo-papers.json](../assets/demo-papers.json)。

```sh
python scripts/orchestrator.py prepare --days 7 --journal "Accident Analysis & Prevention|0001-4575"
python scripts/orchestrator.py history --limit 5
python scripts/orchestrator.py status --run-id RID
```

每个数据源、每个 ISSN 默认最多取 100 条。窗口内 Crossref 使用注册时间，OpenAlex 使用发表时间，PubMed 使用入库时间。跨源按标识符和书目信息归并，摘要优先取较长文本，缺失时按 DOI 查询 PubMed 和 Semantic Scholar。不要把条数当作全量发表统计。受限时可以配置 OPENALEX_API_KEY、NCBI_API_KEY、SEMANTIC_SCHOLAR_API_KEY，按需设置 CROSSREF_MAILTO 或 NCBI_EMAIL。对外查询可能包含 ISSN、期刊名、日期范围、DOI 和配置的联系邮箱。

离线回放可用 `python scripts/orchestrator.py prepare --from-papers "HOME/data/runs/RID/papers.json"`，使用返回的新批次进行预览。正式周报从 orchestrator.py 进入，不直接调用默认立即记账的旧版 fetch_journals.py。

## 外部投递（可选）

默认通道 agent_inbox 仅写 HOME/data/agent_inbox。明确要求邮件时，用用户确认的地址和可信的邮件服务器。通过宿主私密环境变量提供 SMTP_HOST、SMTP_PORT、SMTP_USER、SMTP_PASSWORD、EMAIL_FROM、SMTP_SECURITY（ssl 或 starttls）和 EMAIL_TO。多个邮箱以逗号分隔。可在 HOME/config 下按需创建 delivery.json 和 agent_context.json，结构参考 assets 下的两个 example.json，不把凭证写入仓库。不要向用户索要聊天中的明文口令。

```sh
python scripts/orchestrator.py deliver --run-id RID --report "FILE" --channels email --user-email "recipient@example.org" --dry-run --preview-dir "HOME/data/previews"
```

演练不会发送或提交。正式发送前将地址替换为用户确认的地址，移除 --dry-run 和 --preview-dir 参数，使用 --strict，核对结果后才 commit。可指定 `agent_inbox,email`。为避免地址歧义，邮件发送时优先显式使用 --user-email。失败重试使用同一批次和原文件，已成功通道按批次跳过。

agent_webhook 通过 AGENT_CALLBACK_URL 发送完整周报、论文列表、用户信息及本地路径，敏感信息可能离开设备。只在明确授权并确认接收端后使用可信 HTTPS 地址，按需设 AGENT_CALLBACK_TOKEN 和 AGENT_CALLBACK_SECRET。agent 通道会同时尝试本地收件箱和已配置的 Webhook。飞书使用 feishu、FEISHU_WEBHOOK_URL 和可选的 FEISHU_WEBHOOK_SECRET。

## 每周运行（可选）

仅在用户明确要求时启用调度。优先让宿主定时调用此 Skill，指定运行日、时区、期刊、私有数据目录和交付方式。先手动执行一次预览。宿主需能启动 Agent、读写个人数据目录并访问论文数据源。单独运行 Python 抓取命令不能撰写周报。

```sh
python scripts/scheduler_bridge.py generate-schedule --target windows-codex
python scripts/scheduler_bridge.py generate-schedule --target antigravity
python scripts/scheduler_bridge.py generate-schedule --target webhook-cron
```

任选目标。默认周日 20:00，Asia/Shanghai，仅生成模板，不注册任务。Windows 生成 HOME/scripts/run_weekly_codex.ps1，需安装可用的 Codex CLI 或设置兼容的 AGENT_CLI。计划程序使用本机时区。迁移安装路径后需重新生成模板。外部调度器需自行提供相同的 ACADEMIC_RADAR_HOME、网络权限和 Agent 登录环境。模板中的 weekly-today 只适用于同一天，跨天恢复请使用原始批次号和报告路径。
