# KnowFlow 本地联调约定

相对 /api/v1，Cookie 身份。写请求带 request_id，GET /requests/{request_id}?operation=… 核实。GET /auth/accounts 返回 {items:[{user_id,name,role}]}，POST /auth/login {user_id}、GET /me 返回 {user_id,name,role,scope_revision,permissions:string[]}。仅本机合成账号。GET /access/scope 返回 {scope_revision}。GET /health 返回 {status,models,generation}。

## P02

GET /sessions、POST /sessions {title?}，单条 {session_id,title,updated_at}。所有列表 {items:[]}。GET /sessions/{id}/messages 返回按时间的 {items:[{message_id,origin:"user"|"assistant",text,turn_id,result?}]}。assistant 的 result 同轮次响应，恢复旧会话时未完成的 user 消息也带 state。

POST /sessions/{id}/messages {question,request_id,knowledge_base_ids?:string[],trip_fields?:{city?,departure_date?,purpose?},supersedes_turn_id?}，返回 202 {turn_id,state,revision}。GET /turns/{id} 轮询 {turn_id,revision,state,stage,text?,trace_id?,claims:[{claim_id,claim_key,text,citation_ids:string[]}],citations:[{citation_id,title,locator,text,kind:"document"|"tool"}],draft?:{draft_id,draft_revision,fields:{city,departure_date,purpose,limit,notice},missing_fields:string[]},report?:{report_id,as_of,groups:[{label,currency,amount}]},message_id?,visibility,mode:"local_demo"}。答复文字及引用来自合成资料和本地规则演练，须明确标记“本地演练 · 未调用生成模型”。state 按 09。POST /turns/{id}/cancel {expected_revision,request_id}。GET /citations/{id}、GET /drafts/{id}、GET /reports/{id} 分别返回上述单个对象。PATCH /drafts/{id} {request_id,turn_id,expected_draft_revision,fields:{purpose}}，返回新草稿。适用日用 ISO 日期。示例问题建议“下周去上海出差，住宿上限是多少？需提前申请吗？帮我起草申请。”

## P10 与管理

GET /traces/{id} 返回 {trace_id,turn_id,status,duration_ms,spans:[{span_id,stage,status,duration_ms,detail}],usage:{tokens,cost}}，用量未知为 null。

GET /access/rules 返回 {items:[{rule_id,kb_id,subject_type:"user"|"department",subject_id,action,effect}],subjects:[{subject_type,subject_id,name}],bases:[{kb_id,name}],scope_revision}。POST /access/previews {kb_id,subject_type,subject_id,action:"read"|"manage"|"publish"|"download"|"delete",effect:"allow"|"remove",request_id} → {preview_id,scope_revision,affected_users,expires_at,before,after}。POST /access/changes {preview_id,scope_revision,request_id}，GET /access/changes/{id} → {change_id,status,scope_revision}。

GET /connections 列表与 GET /prompts/{role}/versions 列表各项 {id,name,kind,role,version,active,content,config_id}，role 为 retrieval/business/review。POST /connections/{id}/versions 或 /prompts/{role}/versions {content,request_id,parent_version}，POST /connections/{id}/activate 或 /prompts/{role}/activate {version,expected_version,request_id}。仅本地配置版本，外部模型端点未授权不得实际启用外发。GET /knowledge-bases → {items:[{kb_id,name,description,actions:string[]}]}，POST {name,description,request_id}。
