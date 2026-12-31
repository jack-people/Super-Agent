# 插件、应用、MCP、技能和 Hooks

在系统设置里打开 **插件**。搜索“技能仓库”仍然可以进入技能页。切换设置时会保留当前角色草稿和上次查看的分类，刷新整个页面后恢复默认入口。数量包含停用项，MCP 按服务计数。

## 从目录安装

1. 在“浏览目录”选择“前端交付检查”，核对来源、技能、工具权限和 Hook 模板，安装后手动启用。安装不会调用模型或向外发送消息。
2. 打开插件，选择“前端工程师”，点击“添加或更新到角色”，检查草稿后保存角色。自定义工作流需要单机 `direct_model` 模式。插件与单独挂载的相同技能只加载一次，直接挂载优先。
3. 在新任务中使用该角色。步骤记录会列出插件版本和实际加载的技能。单独调试仍限于临时文件，不会执行真实 MCP。
4. 升级后旧角色继续用已绑定的清单。重新分配才改用新版本。停用只影响新任务中的插件贡献，卸载前应解除角色绑定。在途任务继续使用既有快照，始终受当前授权限制。

“添加 → 安装插件清单”支持本地 JSON。请求上限为 64 KiB。下面的示例引用已有内置技能，不需要安装外部程序。

```json
{
  "schema_version": 1,
  "id": "review-notes",
  "name": "需求复核",
  "version": "1.0.0",
  "description": "整理目标并设计验收用例",
  "skills": [
    {"id": "requirements", "mode": "always"},
    {"id": "testing", "mode": "auto"}
  ],
  "mcp_tools": [],
  "related_apps": ["feishu"],
  "hooks": [{"template_id": "record-tool-failure", "scope": "role"}]
}
```

插件 ID 使用小写字母开头，最多 48 个小写字母、数字、下划线或短横线。版本号用三段非负整数。角色最多引用 16 个插件，展开后最多 12 个技能、64 个 MCP 工具。工具清单填写已登记的只读工具标识。关联应用只提供导航。首版插件模板可引用“记录工具失败”，创建规则时另选角色和项目。不要在清单中写入凭据、命令、网址或脚本。

## 检查接入

- **飞书**。收件、原话题回复、群通知、报告补答分别显示。群通知可独立使用。收件需安装飞书依赖并提供应用凭据、允许的用户与会话。配置修改后按“功能管理”提示重启相关服务。接入消息渠道不会授予云文档访问权限。
- **GitHub**。Webhook、轮询、通知分别配置。入站签名密钥由管理员在部署时设置。检查配置不会向仓库写入内容。
- **MCP**。查看总开关、已登记服务、工具权限和引用角色。服务通过本机可信程序运行，具体步骤见 [MCP 配置](worker-navigation.md)。网页不能写入服务定义。独立执行评审开启时工作流不提供 MCP。变更工具策略后请重新核对角色。
- **技能**。原有文件、文件夹、ZIP 导入、来源筛选、版本回退和角色挂载继续可用。参见[技能和工作流](agent-workflows.md)。

“检查配置”只检查本地状态。最近投递时间来自历史回执，不能证明现在仍在线。多用户环境不汇总跨账号投递时间。

## 设置 Hooks

选择“新建 Hook”，指定项目、触发事件、筛选条件和动作。试运行可输入模拟工具名或结果，不会调用真实工具。新建、编辑、回退后规则都需手动启用。打开“触发记录”查看脱敏结果和版本。

| 事件 | 范围 | 动作 |
| --- | --- | --- |
| PreToolUse | 已通过权限与参数校验的工具，可限定角色、工具 | 记录或拒绝。任务创建时锁定检查，停用不会移除在途任务的已锁定限制 |
| PostToolUse | 已执行的工具，可按成功、失败或超时筛选 | 记录或控制台提醒。前置拒绝不会触发后置规则 |
| 任务状态变化 | 受阻、失败、待验收 | 记录、控制台提醒或复用现有外部通知 |
| 需要澄清 | 指定项目的需求补充事件 | 同上，不自动代答或批准 |

工具 Hook 在单机直连模型执行器的工具调度器生效，不覆盖第三方 CLI 内部动作、角色调试或 Git 提交。提醒显示在 Hooks 页，可刷新查看。飞书群和通用 Webhook 动作复用原有通知策略与投递记录，不额外发一份。关闭 Hook 不会取消原本由系统发送的通知。多用户控制台须指定有权管理项目的身份，未绑定项目选项仅在单一授权用户下可用。

## 备份与回退

备份前停止新任务，等待在途工作与通知结束，停止服务。将原状态目录和本地配置整体备份，保留 `agent-plugins.json`、`plugin-versions/`、`agent-hooks.sqlite`、角色、流程和技能的索引及版本目录。旧程序不能解析新增的角色插件引用。回退到旧版前，在新版中逐个解除绑定并保存，确认角色 JSON 已无 `plugins` 字段，或恢复升级前一致的完整备份。不要把插件提供的权限批量改成永久挂载。

## English quick start

Open **Settings → Plugins**. Browse the local catalog or add a versioned JSON manifest as shown above. Enable the installation, choose a role, review the changes and save the role. Reassign after upgrading to select the new version. Disable before removal and detach every role reference. Existing tasks retain their snapshots and remain subject to current permissions.

Apps show individual Feishu and GitHub capabilities. Configuration checks stay local. MCP lists trusted local stdio services and read-only role tools. The original skill editor and import options remain under Skills. Hooks support scoped pre-tool checks, post-tool records, task status and clarification notifications. Simulate the rule, save it and enable it separately. Alerts appear in the Hooks view. External notifications share existing authorized deliveries and suppression policies. Back up the entire stopped instance before downgrading. Detach plugins from roles before running an older release or restore a consistent pre-upgrade backup.
