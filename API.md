# KnowFlow 本地联调约定

相对 /api/v1，Cookie 身份。写请求带 request_id，GET /requests/{request_id}?operation=… 核实。GET /auth/accounts 返回 {items:[{user_id,name,role}]}，POST /auth/login {user_id}、GET /me 返回 {user_id,name,role,scope_revision,permissions:string[]}。仅本机合成账号。GET /access/scope 返回 {scope_revision}。GET /health 返回 {status,models,generation}。

## KF-003 至 KF-005　受控生成和文档审批

1. 维护者以当前权限请求 `GET /versions/{version_id}/export-policy`。返回 `revision`、`active`、`legacy`、`reviewed_by`、`reviewed_at`、`rules` 和 `scopes`。每个范围的 `id` 由服务器分配，`kind` 为 version、section 或 sheet。使用返回的范围标识，不能以相同标题推定不同版本等价。旧版无细分边界时，仅在明确核对全部合成内容后批准整个版本，或重新导入以获得细粒度范围。
2. 用 `PUT /versions/{version_id}/export-policy` 全量替换该版规则，发送 `{request_id,expected_revision,synthetic,rules:[{scope_id,model,effect}]}`。每个范围和模型只能出现一次。允许规则要求 `synthetic:true`，禁止优先于允许，缺省仅本地。以空数组撤回。版本修订冲突时重新读取核对，不能盲目覆盖。规则变更关联审核人、构建、内容摘要和权限修订号。
3. 员工在消息中指定 `generation_model` 和 `reviewed_only:true` 进入新路径，可附加 `knowledge_base_ids`、`trip_fields`。后端按有效日期检索、重新核权和核准，出站只带提炼任务、已批准的事实与本轮证据序号。只有核对住宿标准时使用必要的模拟等级，单独查询的等级、余额和报表留在本地。无法核实引用或数值时不发布模型概述。若只得到工具结果，按本地规则审核和展示。
4. 仅当本轮同时指定 `allow_fallback:true` 且初稿超时或限流，才尝试另一模型一次。备用路径重新核对许可和费用上限，复用原工具回执。每次尝试记录在 `usage.attempts`。无法确认费用时保留预留，合计用量显示未知。
5. 提示词激活仅影响新轮次。检索角色支持 `【原文优先】` 和 `【结论优先】`，业务角色支持 `【金额优先】` 和 `【时限优先】`，审核角色支持 `【严格核对】`。只有命中的预置指令影响外部整理，其他管理员文本留在本地。审核和发布仍按本地规则执行。

## KF-006 与 KF-007　诊断及监测

评测员在 `POST /evaluations/runs` 发送 `{request_id,experiment:"agents",dataset_revision:"kf-core-v1"}`。隔离比较使用模拟工具和本地候选，没有员工发布或外发。各组分母和限制见[评测约定](backend/EVALUATION.md)。

管理员用 `GET /operations/health` 查看队列、入库、未结预留和最近两个完整五分钟窗口。每窗至少 20 个有效终态且失败率均达到 5% 时告警。样本不足单列。访问原文、草稿和追踪时重新核验可见范围。

## KF-002 兼容接口与用量

登录后请求 `GET /generation/status` 返回 configured、enabled、reason、scope、models、default_model，以及 budget_cny、remaining_cny、reserved_cny、estimated_cny。凭据和服务地址不能通过 HTTP 修改。关闭且未配置预算时，上限和余额为空。已发生的估算费用仍可查。

旧客户端未传 `reviewed_only` 时仅接受 `deepseek-flash` 和 `deepseek-v4-pro`，题目须逐字等于内置差旅、休假或 VPN 示例，不能附加知识范围、表单或替换轮次。该兼容路径要求原始内置版本标记且没有后续审核记录。旧库缺标记时，请使用上方新路径并显式审核。范围不符返回 422，未启用或预算不可用时返回 409。请求号重放复用原轮次。mode 表示选用的流程，实际是否出站需查看 usage.attempts，费用与 Token 缺证时为空。生成核验失败进入 sources_only，发布后若来源不再可见则隐藏 generated_text。

评测员调用 `POST /evaluations/runs`，传 request_id、experiment=models、dataset_revision=kf-core-v1、model_case_limit 和 confirm_external。具体配对、复核与外发限制见[评测约定](backend/EVALUATION.md)。

## P02

GET /sessions、POST /sessions {title?}，单条 {session_id,title,updated_at}。所有列表 {items:[]}。GET /sessions/{id}/messages 返回按时间的 {items:[{message_id,origin:"user"|"assistant",text,turn_id,result?}]}。assistant 的 result 同轮次响应，恢复旧会话时未完成的 user 消息也带 state。

POST /sessions/{id}/messages {question,request_id,generation_model?,reviewed_only?:boolean,allow_fallback?:boolean,knowledge_base_ids?:string[],trip_fields?:{city?,departure_date?,purpose?},supersedes_turn_id?}，返回 202 {turn_id,state,revision}。GET /turns/{id} 轮询 {turn_id,revision,state,stage,text?,trace_id?,claims:[{claim_id,claim_key,text,citation_ids:string[]}],citations:[{citation_id,title,locator,text,kind:"document"|"tool"}],draft?:{draft_id,draft_revision,fields:{city,departure_date,purpose,limit,notice},missing_fields:string[]},report?:{report_id,as_of,groups:[{label,currency,amount}]},message_id?,visibility,mode:"local_demo"|"sources_only"|"deepseek",model?,generated_text?,usage?}。未指定 generation_model 时走原本地流程，规则答复标记“本地演练 · 未调用生成模型”。state 按 09。POST /turns/{id}/cancel {expected_revision,request_id}。GET /citations/{id}、GET /drafts/{id}、GET /reports/{id} 分别返回上述单个对象。PATCH /drafts/{id} {request_id,turn_id,expected_draft_revision,fields:{purpose}}，返回新草稿。适用日用 ISO 日期。示例问题建议“下周去上海出差，住宿上限是多少？需提前申请吗？帮我起草申请。”

## P10 与管理

GET /traces/{id} 返回 {trace_id,turn_id,status,duration_ms,spans:[{span_id,stage,status,duration_ms,detail}],usage:{tokens,cost}}，用量未知为 null。

GET /access/rules 返回 {items:[{rule_id,kb_id,subject_type:"user"|"department",subject_id,action,effect}],subjects:[{subject_type,subject_id,name}],bases:[{kb_id,name}],scope_revision}。POST /access/previews {kb_id,subject_type,subject_id,action:"read"|"manage"|"publish"|"download"|"delete",effect:"allow"|"remove",request_id} → {preview_id,scope_revision,affected_users,expires_at,before,after}。POST /access/changes {preview_id,scope_revision,request_id}，GET /access/changes/{id} → {change_id,status,scope_revision}。

GET /connections 列表与 GET /prompts/{role}/versions 列表各项 {id,name,kind,role,version,active,content,config_id}，role 为 retrieval/business/review。POST /connections/{id}/versions 或 /prompts/{role}/versions {content,request_id,parent_version}，POST /connections/{id}/activate 或 /prompts/{role}/activate {version,expected_version,request_id}。仅本地配置版本，外部模型端点未授权不得实际启用外发。GET /knowledge-bases → {items:[{kb_id,name,description,actions:string[]}]}，POST {name,description,request_id}。
