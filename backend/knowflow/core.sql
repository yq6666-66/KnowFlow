CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS users(user_id text PRIMARY KEY,name text NOT NULL,role text NOT NULL);
CREATE TABLE IF NOT EXISTS departments(department_id text PRIMARY KEY,name text NOT NULL);
CREATE TABLE IF NOT EXISTS memberships(user_id text REFERENCES users,department_id text REFERENCES departments,valid_from timestamptz DEFAULT now(),valid_to timestamptz,PRIMARY KEY(user_id,department_id));
CREATE TABLE IF NOT EXISTS auth_sessions(auth_session_id text PRIMARY KEY,user_id text REFERENCES users,expires_at timestamptz DEFAULT now()+interval '8 hours',revoked_at timestamptz);
CREATE TABLE IF NOT EXISTS policy_state(id int PRIMARY KEY,version bigint NOT NULL);
INSERT INTO policy_state VALUES(1,1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS knowledge_bases(kb_id text PRIMARY KEY,name text NOT NULL UNIQUE,description text NOT NULL DEFAULT '',policy_revision bigint NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS access_rules(rule_id text PRIMARY KEY,kb_id text REFERENCES knowledge_bases,subject_type text CHECK(subject_type IN ('department','user')),subject_id text NOT NULL,action text NOT NULL,effect text CHECK(effect IN ('allow','deny')), UNIQUE(kb_id,subject_type,subject_id,action,effect));
CREATE TABLE IF NOT EXISTS access_previews(preview_id text PRIMARY KEY,actor_id text REFERENCES users,version bigint,params jsonb,expires_at timestamptz DEFAULT now()+interval '5 minutes',change_id text UNIQUE);
CREATE TABLE IF NOT EXISTS audit_events(event_id text PRIMARY KEY,actor_ref text,action text,target text,result text,created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS audit_event_grants(
    event_id text REFERENCES audit_events ON DELETE CASCADE,
    user_id text REFERENCES users,
    granted_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY(event_id,user_id),
    CHECK (expires_at > granted_at AND expires_at <= granted_at + interval '24 hours')
);
CREATE TABLE IF NOT EXISTS emergency_audit(
    sequence_no bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_id text NOT NULL UNIQUE,
    actor_ref text NOT NULL,
    action text NOT NULL CHECK (action IN ('revoke_preview','revoke','cleanup','disable','logout')),
    target text NOT NULL,
    result text NOT NULL,
    occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    replayed_at timestamptz
);
CREATE INDEX IF NOT EXISTS emergency_pending ON emergency_audit(sequence_no) WHERE replayed_at IS NULL;
CREATE TABLE IF NOT EXISTS operation_requests(operation_id text PRIMARY KEY,actor_id text REFERENCES users,operation text,request_id text,args_digest text,status text DEFAULT 'accepted',result jsonb,created_at timestamptz DEFAULT now(),UNIQUE(actor_id,operation,request_id));
CREATE TABLE IF NOT EXISTS config_versions(config_id text PRIMARY KEY,id text NOT NULL,name text NOT NULL,kind text NOT NULL,role text,version int,content text,parent_config_id text REFERENCES config_versions,UNIQUE(id,version));
CREATE TABLE IF NOT EXISTS active_configs(id text PRIMARY KEY,config_id text REFERENCES config_versions);
CREATE TABLE IF NOT EXISTS sessions(session_id text PRIMARY KEY,owner_id text REFERENCES users,title text,updated_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS turns(turn_id text PRIMARY KEY,session_id text REFERENCES sessions,operation_id text UNIQUE REFERENCES operation_requests,supersedes_turn_id text REFERENCES turns,revision int DEFAULT 1,state text NOT NULL,stage text,scope_revision bigint,deadline timestamptz,created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS turn_revisions(turn_id text REFERENCES turns,revision int,config_snapshot jsonb,params jsonb,PRIMARY KEY(turn_id,revision));
CREATE TABLE IF NOT EXISTS agent_tasks(task_id text PRIMARY KEY,turn_id text,revision int,role text,branch text,status text,lease_token text,lease_until timestamptz,FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions,UNIQUE(turn_id,revision,role,branch));
CREATE TABLE IF NOT EXISTS tool_calls(tool_call_id text PRIMARY KEY,turn_id text,revision int,task_id text REFERENCES agent_tasks,tool text,args_digest text,status text,scope_revision bigint,expires_at timestamptz,receipt_ref text,FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions,UNIQUE(turn_id,revision,tool,args_digest,scope_revision));
CREATE TABLE IF NOT EXISTS tool_receipts(receipt_ref text PRIMARY KEY,tool_call_id text UNIQUE REFERENCES tool_calls,subject_id text,tool text,created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS retrieval_hits(task_id text REFERENCES agent_tasks,pass_no int,chunk_id text,ranks jsonb,PRIMARY KEY(task_id,pass_no,chunk_id));
CREATE TABLE IF NOT EXISTS claims(claim_id text PRIMARY KEY,turn_id text,revision int,claim_key text,value jsonb,FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions,UNIQUE(turn_id,revision,claim_key));
CREATE TABLE IF NOT EXISTS claim_sources(source_id text PRIMARY KEY,claim_id text REFERENCES claims,chunk_id text,tool_call_id text REFERENCES tool_calls,locator text,CHECK(num_nonnulls(chunk_id,tool_call_id)=1));
CREATE TABLE IF NOT EXISTS reviews(review_id text PRIMARY KEY,turn_id text,revision int,candidate_digest text,status text,FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions);
CREATE TABLE IF NOT EXISTS review_items(review_id text REFERENCES reviews,claim_id text REFERENCES claims,verdict text,reason_code text,PRIMARY KEY(review_id,claim_id));
CREATE TABLE IF NOT EXISTS publications(publication_id text PRIMARY KEY,turn_id text UNIQUE,revision int,review_id text UNIQUE REFERENCES reviews,access_checked_at timestamptz DEFAULT now(),FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions);
CREATE TABLE IF NOT EXISTS publication_claims(publication_id text REFERENCES publications,claim_id text REFERENCES claims,PRIMARY KEY(publication_id,claim_id));
CREATE TABLE IF NOT EXISTS messages(message_id text PRIMARY KEY,session_id text REFERENCES sessions,turn_id text REFERENCES turns,origin text,text text,publication_id text REFERENCES publications,created_at timestamptz DEFAULT clock_timestamp(),UNIQUE(turn_id,origin));
CREATE TABLE IF NOT EXISTS summaries(session_id text PRIMARY KEY REFERENCES sessions,turn_id text REFERENCES turns,facts jsonb);
CREATE TABLE IF NOT EXISTS drafts(draft_id text PRIMARY KEY,session_id text REFERENCES sessions,publication_id text UNIQUE REFERENCES publications,draft_revision int DEFAULT 1,edited_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS draft_fields(draft_id text REFERENCES drafts,field_key text,value text,source_claim_id text REFERENCES claims,PRIMARY KEY(draft_id,field_key));
CREATE TABLE IF NOT EXISTS traces(trace_id text PRIMARY KEY,turn_id text UNIQUE REFERENCES turns,status text,duration_ms int DEFAULT 0);
CREATE TABLE IF NOT EXISTS spans(span_id text PRIMARY KEY,trace_id text REFERENCES traces,stage text,status text,duration_ms int,detail text,created_at timestamptz DEFAULT clock_timestamp());
CREATE TABLE IF NOT EXISTS model_attempts(attempt_id text PRIMARY KEY,operation_id text REFERENCES operation_requests,config_id text REFERENCES config_versions,task_id text REFERENCES agent_tasks,purpose text,status text,actual_model text,UNIQUE(operation_id,purpose));
CREATE TABLE IF NOT EXISTS budget_entries(entry_id text PRIMARY KEY,operation_id text REFERENCES operation_requests,attempt_id text REFERENCES model_attempts,entry_type text,amount numeric,receipt_ref text,UNIQUE(attempt_id,entry_type,receipt_ref));
CREATE INDEX IF NOT EXISTS messages_session ON messages(session_id,created_at);
CREATE INDEX IF NOT EXISTS claim_source_chunk ON claim_sources(chunk_id);
CREATE INDEX IF NOT EXISTS tasks_lease ON agent_tasks(status,lease_until);
CREATE INDEX IF NOT EXISTS span_order ON spans(trace_id,created_at);
ALTER TABLE tool_receipts ADD COLUMN IF NOT EXISTS result_digest text;
-- All amounts are integer micro-yuan at the peak, uncached tariff.
CREATE TABLE IF NOT EXISTS deepseek_attempts(
    attempt_id text PRIMARY KEY,
    actor_id text NOT NULL REFERENCES users,
    purpose text NOT NULL CHECK (purpose IN ('chat','evaluation')),
    request_id text NOT NULL,
    task_id text REFERENCES agent_tasks,
    scope_revision bigint NOT NULL,
    model text NOT NULL,
    prompt_version text NOT NULL,
    payload_digest text NOT NULL,
    status text NOT NULL,
    duration_ms int,
    prompt_tokens int,
    completion_tokens int,
    estimated_micro bigint CHECK (estimated_micro>=0),
    reserved_micro bigint NOT NULL CHECK (reserved_micro>=0),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(actor_id,purpose,request_id)
);
CREATE INDEX IF NOT EXISTS deepseek_by_task ON deepseek_attempts(task_id);
CREATE TABLE IF NOT EXISTS generated_summaries(
    publication_id text PRIMARY KEY REFERENCES publications,
    attempt_id text NOT NULL UNIQUE REFERENCES deepseek_attempts,
    summary text NOT NULL
);

CREATE TABLE IF NOT EXISTS reviewed_packets(
    task_id text REFERENCES agent_tasks,
    model text NOT NULL,
    packet_digest text NOT NULL,
    PRIMARY KEY (task_id,model)
);

CREATE TABLE IF NOT EXISTS field_plans (
    turn_id text, revision int, decision jsonb NOT NULL,
    PRIMARY KEY(turn_id,revision),
    FOREIGN KEY(turn_id,revision) REFERENCES turn_revisions ON DELETE CASCADE
);
