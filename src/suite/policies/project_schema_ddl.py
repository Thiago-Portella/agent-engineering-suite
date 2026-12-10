# Role: value
"""DDL canônico e ordem determinística do banco estruturado de estado de projeto (.agents/project.sql)."""

PROJECT_SCHEMA_VERSION: int = 1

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
    proposal TEXT NOT NULL DEFAULT '',
    tech_notes TEXT NOT NULL DEFAULT '',
    rejected_alternatives TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'draft',
    updated_at TEXT NOT NULL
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
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    feature TEXT NOT NULL,
    subtask_id TEXT NOT NULL,
    title TEXT NOT NULL,
    role TEXT NOT NULL,
    target_files TEXT NOT NULL DEFAULT '[]',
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

CREATE INDEX IF NOT EXISTS idx_criteria_spec
    ON acceptance_criteria(spec_id);

CREATE INDEX IF NOT EXISTS idx_gaps_status_blocking
    ON reachability_gaps(status, blocking);

CREATE INDEX IF NOT EXISTS idx_tasks_feature_status
    ON tasks(feature, status);

CREATE INDEX IF NOT EXISTS idx_reviews_spec_digest
    ON review_audits(spec_id, files_digest);
"""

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
            "id", "title", "milestone", "scope_kind", "proposal",
            "tech_notes", "rejected_alternatives", "status", "updated_at",
        ),
        "id",
    ),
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
    ("knowledge_notes", ("id", "kind", "priority", "topic", "body", "updated_at"), "id"),
    (
        "tasks",
        ("feature", "subtask_id", "title", "role", "target_files", "status", "summary", "updated_at"),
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
)
