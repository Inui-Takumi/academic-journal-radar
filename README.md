# Academic Journal Radar  学术期刊周报

让本地 Agent 按期刊检索最近一周的论文，比较研究方法和结论，生成带 DOI 和证据来源的中文 Markdown 周报。

Track journals by ISSN across Crossref, OpenAlex and PubMed. Your local agent reads the retrieved evidence and writes a weekly digest. Python 3.11+ standard library only.

## 安装

需要 Git、Python 3.11 或更高版本，以及能读取 [Agent Skills](https://agentskills.io/specification)、执行本地脚本、读写文件并联网的 Agent。脚本不单独调用大模型 API。阅读和写作由当前 Agent 完成，仍需使用该 Agent 的模型服务。

在 PowerShell、bash 或 zsh 中，按实际使用的 Agent **选择一组命令**。如果系统使用 python3 或 py -3.11，请替换 python。安装第三方 Skill 前先检查 [入口指令](SKILL.md) 和 [脚本](scripts)。

### Codex

使用 [Codex 用户级 Skill 目录](https://developers.openai.com/codex/skills/)。

```sh
git clone https://github.com/Inui-Takumi/academic-journal-radar.git "$HOME/.agents/skills/academic-journal-radar"
python "$HOME/.agents/skills/academic-journal-radar/scripts/setup_radar.py"
```

在新会话中输入以下请求。如果未发现技能，重启 Codex 并检查技能列表。

> $academic-journal-radar 请检索 Accident Analysis & Prevention 近 7 天收录的论文，按交通安全研究主题生成中文周报预览，列出 DOI，注明摘要缺失和来源异常。只在本地预览，不发邮件、不标记已报。

### Claude Code

使用 [Claude Code 个人 Skill 目录](https://code.claude.com/docs/en/skills)。

```sh
git clone https://github.com/Inui-Takumi/academic-journal-radar.git "$HOME/.claude/skills/academic-journal-radar"
python "$HOME/.claude/skills/academic-journal-radar/scripts/setup_radar.py"
```

在 Claude Code 输入 `/academic-journal-radar 生成最近七天的中文期刊周报预览`。

### 其他本地 Agent 或 ZIP 安装

下载仓库 ZIP，解压后将整个文件夹重命名为 `academic-journal-radar`，放入宿主指定的技能目录，使路径为 `技能目录/academic-journal-radar/SKILL.md`。进入该文件夹运行 `python scripts/setup_radar.py`。若宿主不支持自动发现，可让具备本地脚本权限的 Agent 读取这个 SKILL.md，再按要求执行。只上传 SKILL.md 会缺少检索代码和模板。

## 自定义追踪范围

想先离线体验时，向 Agent 说“请用 academic-journal-radar 自带的 assets/demo-papers.json 生成一份模拟周报并校验”。[示例快照](assets/demo-papers.json) 中的期刊和论文均为虚构，仅供本地预览。

初始化会打印用户数据目录，默认是 `~/.academic-journal-radar`。重复运行只补齐缺失的模板。首次默认启用 Accident Analysis & Prevention，可换成其他学科。向 Agent 提出“将 Safety Science 加到长期追踪列表，优先关注行人与骑行者安全”即可，也可直接编辑下列文件。

| 用户数据目录中的文件 | 用途 |
| --- | --- |
| config/journals.md | 每行写刊名和 ISSN，如 `Safety Science \| 0925-7535` |
| config/interests.md | 用自然语言描述研究方向与写作偏好 |
| config/authors.md | 每行一位重点作者，仅匹配追踪范围内的论文 |
| reports/ | Markdown 周报 |
| data/runs/ | 按批次保存检索结果、Agent 输入和执行状态 |
| data/seen_papers.json | 已完成归档的跨周去重记录 |

此目录独立于仓库，同一用户的两个 Agent 默认共用。需要隔离时，在初始化和运行 Agent 前设置 `ACADEMIC_RADAR_HOME` 为另一个绝对路径。若只允许写当前工作区，选用工作区内已忽略版本控制的专用目录，放在 Skill 目录外。

## 周报与隐私

- **预览**会检索并保存本地批次。正式要求“生成并在本地归档”后，校验、写入本地收件箱并提交已报台账。默认不发邮件，不注册计划任务。
- **定时运行**需要已配置的宿主或调度器，到点唤醒 Agent。安装后可提出“每周日北京时间 20 点生成并本地归档，先给我看调度方案”。更多选项见[操作说明](references/usage.md)。
- **证据范围**覆盖摘要、简短概述和题录，不保证获得全文。数据源的注册、发表和入库日期可能不同。脚本优先选择较长摘要并按 DOI 尝试补全。限流或网络故障可能导致结果不完整。
- **网络与数据**会向学术数据源查询期刊和论文标识符，补摘要时可能查询 Semantic Scholar。Agent 阅读的内容会按宿主的模型和隐私设置处理。请勿提交个人配置、API 密钥、投递回执或周报。

## 更新与卸载

进入已克隆的 Skill 目录，运行以下命令。更新前检查上游改动。ZIP 安装可替换整个程序目录，保留独立的数据目录。

```sh
git pull --ff-only
python scripts/setup_radar.py
```

卸载时先停用自己注册的调度任务，再移走对应的 Skill 文件夹。个人配置和历史报告仍保留在用户数据目录。

## 开发验证

在仓库根目录运行 `python -B -S -m unittest discover -s tests -v`。离线测试包括临时用户目录、模拟数据源、去重、周报校验、投递回执和调度模板。网络连通性和实际邮件送达需在目标环境另行确认。

## 来源

[Paper Radar](https://github.com/liuliuliu0221/paper-radar) 提供多源检索、归并和过滤代码，见 [MIT 许可及原作者声明](vendor/paper_radar/LICENSE)。纯文本配置参考 [SciArgus](https://github.com/GMoncrieff/SciArgus)，由 Agent 阅读和撰稿的工作方式参考 [iDeer](https://github.com/AI45Lab/iDeer)。
