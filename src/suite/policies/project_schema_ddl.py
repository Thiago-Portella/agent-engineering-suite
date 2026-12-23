# Role: value
"""DDL canônico e ordem determinística do banco estruturado de estado de projeto (.agents/project.sql)."""

PROJECT_SCHEMA_VERSION: int = 1
PROJECT_DB_USER_VERSION: int = 14

PROJECT_SCHEMA_SQL: str = """\
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS project_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vision_items (
    id TEXT PRIMARY KEY,
    milestone TEXT NOT NULL,
    domain TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'planned',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS specs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    milestone TEXT NOT NULL DEFAULT '',
    scope_kind TEXT NOT NULL DEFAULT 'user_facing',
    domain_scope TEXT NOT NULL DEFAULT '',
    proposal TEXT NOT NULL DEFAULT '',
    tech_notes TEXT NOT NULL DEFAULT '',
    rejected_alternatives TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spec_vision_links (
    spec_id TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE,
    vision_item_id TEXT NOT NULL REFERENCES vision_items(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (spec_id, vision_item_id)
);

CREATE TABLE IF NOT EXISTS spec_dependencies (
    spec_id TEXT NOT NULL,
    depends_on_spec_id TEXT NOT NULL,
    PRIMARY KEY (spec_id, depends_on_spec_id),
    FOREIGN KEY (spec_id) REFERENCES specs(id) ON DELETE CASCADE,
    FOREIGN KEY (depends_on_spec_id) REFERENCES specs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS acceptance_criteria (
    id TEXT PRIMARY KEY,
    spec_id TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE,
    given_when_then TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    entry_point TEXT NOT NULL DEFAULT '',
    e2e_evidence TEXT NOT NULL DEFAULT '',
    vision_item_id TEXT REFERENCES vision_items(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    rationale TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'decided',
    approved_by_human INTEGER NOT NULL DEFAULT 0,
    superseded_by TEXT REFERENCES decisions(id) ON DELETE SET NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reachability_gaps (
    id TEXT PRIMARY KEY,
    spec_id TEXT REFERENCES specs(id) ON DELETE SET NULL,
    criterion_id TEXT REFERENCES acceptance_criteria(id) ON DELETE SET NULL,
    vision_item_id TEXT REFERENCES vision_items(id) ON DELETE SET NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    blocking INTEGER NOT NULL DEFAULT 1,
    target_milestone TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS modules (
    path TEXT PRIMARY KEY,
    role TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    line_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_notes (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'medium',
    topic TEXT NOT NULL,
    body TEXT NOT NULL,
    path_globs TEXT NOT NULL DEFAULT '[]',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    feature TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    title TEXT NOT NULL,
    role TEXT NOT NULL,
    target_files TEXT NOT NULL DEFAULT '[]',
    context_files TEXT NOT NULL DEFAULT '[]',
    reference_files TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'pending',
    summary TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (feature, subtask_id)
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    feature TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    depends_on TEXT NOT NULL,
    PRIMARY KEY (feature, subtask_id, depends_on),
    FOREIGN KEY (feature, subtask_id) REFERENCES tasks(feature, subtask_id) ON DELETE CASCADE,
    FOREIGN KEY (feature, depends_on) REFERENCES tasks(feature, subtask_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS review_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id TEXT REFERENCES specs(id) ON DELETE SET NULL,
    files_digest TEXT NOT NULL,
    reviewer_role TEXT NOT NULL,
    reviewer_conv_id TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL,
    reachability_json TEXT NOT NULL DEFAULT '[]',
    orphans_checked INTEGER NOT NULL DEFAULT 0,
    vision_alignment TEXT NOT NULL DEFAULT '',
    e2e_evidence TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS review_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    spec_id TEXT NOT NULL REFERENCES specs(id) ON DELETE CASCADE,
    reviewer_conv_id TEXT NOT NULL,
    reviewer_role TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('criterion', 'vision', 'promise')),
    target_id TEXT NOT NULL,
    writer_ref TEXT NOT NULL,
    consumer_ref TEXT NOT NULL,
    test_ref TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK (outcome IN ('fulfilled_full', 'simplified_with_cut', 'not_met')),
    notes TEXT NOT NULL DEFAULT '',
    files_digest TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS gate_telemetry (
    gate_stage TEXT NOT NULL,
    rule_code TEXT NOT NULL,
    outcome TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0 CHECK (hit_count >= 0),
    PRIMARY KEY (gate_stage, rule_code, outcome)
);

CREATE INDEX IF NOT EXISTS idx_spec_dependencies_depends ON spec_dependencies(depends_on_spec_id);
CREATE INDEX IF NOT EXISTS idx_criteria_spec ON acceptance_criteria(spec_id);
CREATE INDEX IF NOT EXISTS idx_gaps_status_blocking ON reachability_gaps(status, blocking);
CREATE INDEX IF NOT EXISTS idx_tasks_feature_status ON tasks(feature, status);
CREATE INDEX IF NOT EXISTS idx_reviews_spec_digest ON review_audits(spec_id, files_digest);
CREATE INDEX IF NOT EXISTS idx_review_verifications_spec ON review_verifications(spec_id, reviewer_role);
"""

# Migrações idempotentes de colunas para bancos existentes antes das adições v11/v13.
PROJECT_SCHEMA_COLUMN_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("specs", "domain_scope", "ALTER TABLE specs ADD COLUMN domain_scope TEXT NOT NULL DEFAULT ''"),
    ("knowledge_notes", "path_globs", "ALTER TABLE knowledge_notes ADD COLUMN path_globs TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "context_files", "ALTER TABLE tasks ADD COLUMN context_files TEXT NOT NULL DEFAULT '[]'"),
    ("tasks", "reference_files", "ALTER TABLE tasks ADD COLUMN reference_files TEXT NOT NULL DEFAULT '[]'"),
)

# Ordem topológica de FKs garantindo reimportação determinística de .agents/project.sql.
DUMP_TABLE_ORDER: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("project_meta", ("key", "value", "updated_at"), "key"),
    (
        "vision_items",
        ("id", "milestone", "domain", "title", "description", "status", "updated_at"),
        "id",
    ),
    (
        "specs",
        (
            "id", "title", "milestone", "scope_kind", "domain_scope", "proposal",
            "tech_notes", "rejected_alternatives", "status", "updated_at",
        ),
        "id",
    ),
    ("spec_vision_links", ("spec_id", "vision_item_id", "created_at"), "spec_id, vision_item_id"),
    ("spec_dependencies", ("spec_id", "depends_on_spec_id"), "spec_id, depends_on_spec_id"),
    (
        "acceptance_criteria",
        (
            "id", "spec_id", "given_when_then", "status",
            "entry_point", "e2e_evidence", "vision_item_id", "updated_at",
        ),
        "spec_id, id",
    ),
    (
        "decisions",
        ("id", "title", "rationale", "status", "approved_by_human", "superseded_by", "updated_at"),
        "id",
    ),
    (
        "reachability_gaps",
        (
            "id", "spec_id", "criterion_id", "vision_item_id", "title",
            "detail", "blocking", "target_milestone", "status", "updated_at",
        ),
        "id",
    ),
    ("modules", ("path", "role", "summary", "line_count", "status", "updated_at"), "path"),
    ("knowledge_notes", ("id", "kind", "priority", "topic", "body", "path_globs", "updated_at"), "id"),
    (
        "tasks",
        (
            "feature", "subtask_id", "title", "role", "target_files",
            "context_files", "reference_files", "status", "summary", "updated_at",
        ),
        "feature, subtask_id",
    ),
    ("task_dependencies", ("feature", "subtask_id", "depends_on"), "feature, subtask_id, depends_on"),
    (
        "review_audits",
        (
            "id", "spec_id", "files_digest", "reviewer_role", "reviewer_conv_id",
            "verdict", "reachability_json", "orphans_checked", "vision_alignment",
            "e2e_evidence", "summary", "created_at",
        ),
        "id",
    ),
    (
        "review_verifications",
        (
            "id", "spec_id", "reviewer_conv_id", "reviewer_role", "kind", "target_id",
            "writer_ref", "consumer_ref", "test_ref", "outcome", "notes", "files_digest", "created_at",
        ),
        "id",
    ),
    ("gate_telemetry", ("gate_stage", "rule_code", "outcome", "hit_count"), "gate_stage, rule_code, outcome"),
)
