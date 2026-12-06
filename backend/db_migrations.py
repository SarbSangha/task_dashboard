import re

from sqlalchemy import event, text
from providers.chatgpt.migrations import ensure_chatgpt_postgres_schema, ensure_chatgpt_sqlite_schema
from providers.elevenlabs.migrations import ensure_elevenlabs_postgres_schema, ensure_elevenlabs_sqlite_schema
from providers.envato.migrations import ensure_envato_postgres_schema, ensure_envato_sqlite_schema
from providers.flow.migrations import ensure_flow_postgres_schema, ensure_flow_sqlite_schema
from providers.freepik.migrations import ensure_freepik_postgres_schema, ensure_freepik_sqlite_schema
from providers.grammarly_docs.migrations import ensure_grammarly_docs_postgres_schema, ensure_grammarly_docs_sqlite_schema
from providers.heygen.migrations import ensure_heygen_postgres_schema, ensure_heygen_sqlite_schema
from providers.higgsfield.migrations import ensure_higgsfield_postgres_schema, ensure_higgsfield_sqlite_schema

DEFAULT_DEPARTMENT_DIRECTORY = (
    "CREATIVE",
    "CONTENT",
    "CONTENT CREATOR",
    "CRACK TEAM",
    "DIGITAL",
    "GEN AI",
    "INTERNAL BRANDS",
    "3D Visualizer",
)

DEFAULT_TOOL_DIRECTORY = (
    {
        "name": "Claude",
        "slug": "claude",
        "category": "AI",
        "description": "Anthropic Claude assistant",
        "website_url": "https://claude.ai/",
        "login_url": "https://claude.ai/login",
        "icon": "Bot",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Grammarly",
        "slug": "grammarly",
        "category": "Writing",
        "description": "AI writing assistant",
        "website_url": "https://www.grammarly.com/",
        "login_url": "https://www.grammarly.com/signin",
        "icon": "Type",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Enhancor",
        "slug": "enhancor",
        "category": "AI",
        "description": "Enhancor AI workspace",
        "website_url": "https://enhancor.ai/",
        "login_url": "https://app.enhancor.ai/auth",
        "icon": "Globe",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Suno",
        "slug": "suno",
        "category": "AI",
        "description": "Suno AI music generator",
        "website_url": "https://suno.com/",
        "login_url": "https://suno.com/",
        "icon": "Globe",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Epidemic Sound",
        "slug": "epidemic-sound",
        "category": "AI",
        "description": "Epidemic Sound royalty-free music and sound effects",
        "website_url": "https://www.epidemicsound.com/",
        "login_url": "https://www.epidemicsound.com/",
        "icon": "Globe",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Splice",
        "slug": "splice",
        "category": "AI",
        "description": "Splice royalty-free samples and sounds",
        "website_url": "https://splice.com/sounds",
        "login_url": "https://splice.com/sounds",
        "icon": "Globe",
        "launch_mode": "extension_autofill",
        "status": "active",
        "is_active": True,
    },
    {
        "name": "Cursor",
        "slug": "cursor",
        "category": "AI",
        "description": "Cursor AI code editor",
        "website_url": "https://cursor.com/",
        "login_url": "https://cursor.com/dashboard",
        "icon": "Cpu",
        # A desktop app: there's no web login to autofill - the tile just
        # opens cursor.com's dashboard (where the usage CSV is exported).
        "launch_mode": "external_link",
        "status": "active",
        "is_active": True,
    },
)


def _table_columns(conn, table_name: str) -> set[str]:
    rows = conn.execute(text(f"PRAGMA table_info('{table_name}')")).mappings().all()
    return {row["name"] for row in rows}


def ensure_user_avatar_keys(conn) -> int:
    """Round 11: fill users.avatar_key for photos stored before the column existed (rows with a
    data-URL photo and no key). Idempotent; a no-op once every photo has its key."""
    from utils.avatar_urls import avatar_key_of

    rows = conn.execute(text(
        "SELECT id, avatar FROM users WHERE avatar_key IS NULL AND avatar LIKE 'data:image/%'"
    )).fetchall()
    for user_id, avatar in rows:
        conn.execute(text("UPDATE users SET avatar_key = :key WHERE id = :id"),
                     {"key": avatar_key_of(avatar), "id": user_id})
    return len(rows)


def _table_exists(conn, table_name: str) -> bool:
    dialect_name = getattr(getattr(conn, "dialect", None), "name", "")
    if dialect_name == "postgresql":
        row = conn.execute(
            text(
                """
                SELECT 1
                FROM information_schema.tables
                WHERE table_schema = 'public' AND table_name = :name
                LIMIT 1
                """
            ),
            {"name": table_name},
        ).fetchone()
        return row is not None

    row = conn.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name=:name"),
        {"name": table_name},
    ).fetchone()
    return row is not None


def _pg_type_exists(conn, type_name: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM pg_type t
            JOIN pg_namespace n ON n.oid = t.typnamespace
            WHERE n.nspname = 'public' AND t.typname = :type_name
            LIMIT 1
            """
        ),
        {"type_name": type_name},
    ).fetchone()
    return row is not None


def _pg_columns_using_type(conn, udt_name: str) -> list[tuple[str, str]]:
    rows = conn.execute(
        text(
            """
            SELECT table_name, column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND udt_name = :udt_name
            ORDER BY table_name, column_name
            """
        ),
        {"udt_name": udt_name},
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


def _pg_column_exists(conn, table_name: str, column_name: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = :table_name
              AND column_name = :column_name
            LIMIT 1
            """
        ),
        {"table_name": table_name, "column_name": column_name},
    ).fetchone()
    return row is not None


def _pg_add_column_if_missing(conn, table_name: str, column_name: str, sql_type: str) -> None:
    if _pg_column_exists(conn, table_name, column_name):
        return
    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {sql_type}"))


def _pg_column_is_not_null(conn, table_name: str, column_name: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = :table_name AND column_name = :column_name
            """
        ),
        {"table_name": table_name, "column_name": column_name},
    ).first()
    return bool(row) and row[0] == "NO"


# --- Deploy-time locking -----------------------------------------------------
# The whole Postgres migration runs in ONE transaction, and a CREATE INDEX
# takes a lock that blocks every write to its table until that transaction
# commits - even with IF NOT EXISTS, because Postgres locks the table before it
# checks whether the index exists. With ~500 such statements, every deploy
# froze writes to most tables for the full run (measured: activity heartbeats
# waiting up to 116 s). An index that already exists is now skipped before the
# statement reaches Postgres, so only genuinely new indexes lock anything.
_CREATE_INDEX_IF_NOT_EXISTS = re.compile(
    r'^\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?IF\s+NOT\s+EXISTS\s+'
    r'("(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)\s+ON\s',
    re.IGNORECASE,
)


def _skip_existing_index(connection, cursor, statement, parameters, context, executemany):  # noqa: ANN001
    if executemany or parameters:
        return statement, parameters
    match = _CREATE_INDEX_IF_NOT_EXISTS.match(statement)
    if not match:
        return statement, parameters
    # to_regclass resolves the name exactly as CREATE INDEX would (quoting and
    # case folding included) and takes no lock. Postgres skips an existing
    # relation of that name too, so the outcome is the same, minus the lock.
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (match.group(1),))
    if cursor.fetchone()[0]:
        return "SELECT 1", parameters
    return statement, parameters


# Indexes that cost more than they give: dropped CONCURRENTLY after the main
# transaction, so neither reads nor writes on the table are blocked.
_UNUSED_INDEXES_TO_DROP = (
    # user_activities.status / last_seen change on every activity heartbeat;
    # indexing them made each heartbeat rewrite all six indexes on the table
    # (0% in-place updates). Used 1 and 0 times; readers filter by date.
    "ix_user_activities_status",
    "ix_user_activities_last_seen",
)


def _drop_unused_indexes(engine) -> None:
    """Best effort: a failure is printed and retried on the next deploy, never
    fatal. lock_timeout keeps it from queueing behind a long transaction."""
    # DROP INDEX CONCURRENTLY cannot run inside a transaction. SQLAlchemy's
    # AUTOCOMMIT option fails here ("connection in transaction status
    # INTRANS": database_config's connect hook leaves one open), so the
    # driver connection is switched to autocommit directly and restored after.
    try:
        pooled = engine.raw_connection()
    except Exception as exc:  # noqa: BLE001
        print(f"Skipped dropping unused indexes (will retry next deploy): {exc}", flush=True)
        return
    try:
        driver = pooled.driver_connection
        driver.rollback()
        driver.autocommit = True
        try:
            with driver.cursor() as cursor:
                cursor.execute("SET lock_timeout = '5s'")
                try:
                    for index_name in _UNUSED_INDEXES_TO_DROP:
                        cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (index_name,))
                        if cursor.fetchone()[0]:
                            cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}")
                            print(f"Dropped unused index {index_name}", flush=True)
                finally:
                    cursor.execute("RESET lock_timeout")
        finally:
            driver.autocommit = False
    except Exception as exc:  # noqa: BLE001
        print(f"Skipped dropping unused indexes (will retry next deploy): {exc}", flush=True)
    finally:
        pooled.close()


# Provider generations tables whose Capture Center cards admins can edit - see
# routers/provider_card_admin_router.py.
CARD_ADMIN_GENERATION_TABLES = (
    "freepik_generations",
    "higgsfield_generations",
    "heygen_generations",
    "suno_generations",
    "elevenlabs_generations",
    "envato_generations",
    "flow_generations",
)


def _ensure_card_admin_columns(conn) -> None:
    is_postgres = conn.dialect.name == "postgresql"
    for table_name in CARD_ADMIN_GENERATION_TABLES:
        if not _table_exists(conn, table_name):
            continue
        if is_postgres:
            _pg_add_column_if_missing(conn, table_name, "admin_edit_json", "JSON")
            _pg_add_column_if_missing(conn, table_name, "archived_at", "TIMESTAMP")
        else:
            columns = _table_columns(conn, table_name)
            if "admin_edit_json" not in columns:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN admin_edit_json JSON"))
            if "archived_at" not in columns:
                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN archived_at DATETIME"))
        conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table_name}_archived_at ON {table_name}(archived_at)"))

    # Admin-entered card credits (utils/admin_card_credits.py), Kling's and every provider's projection.
    if _table_exists(conn, "generation_records"):
        if is_postgres:
            _pg_add_column_if_missing(conn, "generation_records", "admin_credits", "DOUBLE PRECISION")
        elif "admin_credits" not in _table_columns(conn, "generation_records"):
            conn.execute(text("ALTER TABLE generation_records ADD COLUMN admin_credits FLOAT"))


def _pg_constraint_exists(conn, constraint_name: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT 1
            FROM pg_constraint
            WHERE conname = :constraint_name
            LIMIT 1
            """
        ),
        {"constraint_name": constraint_name},
    ).fetchone()
    return row is not None


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _seed_departments(conn) -> None:
    for department_name in DEFAULT_DEPARTMENT_DIRECTORY:
        conn.execute(
            text(
                """
                INSERT INTO department_directory (name, is_active, created_at, updated_at)
                SELECT CAST(:insert_name AS VARCHAR(120)), CAST(:insert_active AS BOOLEAN), CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM department_directory
                    WHERE LOWER(TRIM(name)) = LOWER(TRIM(CAST(:match_name AS TEXT)))
                )
                """
            ),
            {
                "insert_name": department_name,
                "insert_active": True,
                "match_name": department_name,
            },
        )


def _seed_default_tools(conn) -> None:
    if not _table_exists(conn, "it_portal_tools"):
        return

    for tool in DEFAULT_TOOL_DIRECTORY:
        conn.execute(
            text(
                """
                INSERT INTO it_portal_tools (
                    name,
                    slug,
                    category,
                    description,
                    website_url,
                    login_url,
                    icon,
                    launch_mode,
                    status,
                    is_active,
                    created_at,
                    updated_at
                )
                SELECT
                    CAST(:insert_name AS TEXT),
                    CAST(:insert_slug AS TEXT),
                    CAST(:insert_category AS TEXT),
                    CAST(:insert_description AS TEXT),
                    CAST(:insert_website_url AS TEXT),
                    CAST(:insert_login_url AS TEXT),
                    CAST(:insert_icon AS TEXT),
                    CAST(:insert_launch_mode AS TEXT),
                    CAST(:insert_status AS TEXT),
                    CAST(:insert_is_active AS BOOLEAN),
                    CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP
                WHERE NOT EXISTS (
                    SELECT 1
                    FROM it_portal_tools
                    WHERE LOWER(TRIM(slug)) = LOWER(TRIM(CAST(:match_slug AS TEXT)))
                )
                """
            ),
            {
                "insert_name": tool["name"],
                "insert_slug": tool["slug"],
                "insert_category": tool["category"],
                "insert_description": tool["description"],
                "insert_website_url": tool["website_url"],
                "insert_login_url": tool["login_url"],
                "insert_icon": tool["icon"],
                "insert_launch_mode": tool["launch_mode"],
                "insert_status": tool["status"],
                "insert_is_active": tool["is_active"],
                "match_slug": tool["slug"],
            },
        )


def _migrate_enum_type(conn, old_type: str, new_type: str) -> None:
    if not _pg_type_exists(conn, old_type) or not _pg_type_exists(conn, new_type):
        return

    for table_name, column_name in _pg_columns_using_type(conn, old_type):
        table_sql = _quote_ident(table_name)
        column_sql = _quote_ident(column_name)
        conn.execute(
            text(
                f"""
                ALTER TABLE {table_sql}
                ALTER COLUMN {column_sql} TYPE {new_type}
                USING LOWER({column_sql}::text)::{new_type}
                """
            )
        )

    if not _pg_columns_using_type(conn, old_type):
        conn.execute(text(f"DROP TYPE IF EXISTS {old_type}"))


def _ensure_postgres_schema(conn) -> None:
    """Best-effort enum cleanup for legacy PostgreSQL schemas."""
    # Convert legacy enum type names to canonical type names used by models_new.py
    _migrate_enum_type(conn, "participantrole", "participant_role")
    _migrate_enum_type(conn, "taskstatus", "task_status")
    _pg_add_column_if_missing(conn, "users", "enforce_active_task_policy", "BOOLEAN NOT NULL DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "users", "is_deleted", "BOOLEAN DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "users", "deleted_reason", "TEXT")
    # Round 11 (BUG-R11-B1-06 / SEC-R11-B1-10): indexed key of the uploaded photo (see
    # utils/avatar_urls.py); filled for existing photos once by ensure_user_avatar_keys.
    _pg_add_column_if_missing(conn, "users", "avatar_key", "VARCHAR(32)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_avatar_key ON users (avatar_key)"))
    ensure_user_avatar_keys(conn)
    # Round 11 (BUG-R11-B4-07): download / search normalizers look up their row by the capture
    # event (idempotent replays) - an index so that lookup is not a scan.
    for _table in ("freepik_search_queries", "freepik_downloads", "envato_downloads", "epidemic_downloads", "splice_downloads"):
        if _table_exists(conn, _table):
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{_table}_source_capture_event_id "
                              f"ON {_table} (source_capture_event_id)"))
    _pg_add_column_if_missing(conn, "users", "deleted_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "users", "deleted_by", "INTEGER")
    _pg_add_column_if_missing(conn, "users", "session_revoked_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "backup_codes_encrypted", "TEXT")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "totp_secret_encrypted", "TEXT")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "linked_credential_id", "INTEGER")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "login_method", "VARCHAR(40) DEFAULT 'email_password'")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "renewal_date", "DATE")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_renewal_date ON it_portal_tool_credentials(renewal_date)"))

    # Single-seat tool lock (e.g. Semrush only allows one signed-in session
    # at a time) -- see ITPortalTool.single_seat in models_new.py.
    _pg_add_column_if_missing(conn, "it_portal_tools", "single_seat", "BOOLEAN NOT NULL DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "it_portal_tools", "active_session_user_id", "INTEGER")
    _pg_add_column_if_missing(conn, "it_portal_tools", "active_session_started_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "it_portal_tools", "active_session_heartbeat_at", "TIMESTAMP")

    # Tool Renew configuration (Admin Queue -> Tool Renew: credit system
    # on/off, renewal type, auto-renew, purchase date, cost -- see
    # utils/tool_renewal_service.py). Backward compatible: every existing
    # row keeps behaving exactly like before (MANUAL renewal, no auto-renew,
    # credit system off) until an admin opens Configure.
    credit_enabled_is_new = not _pg_column_exists(conn, "it_portal_tool_credentials", "credit_enabled")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "credit_enabled", "BOOLEAN NOT NULL DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "renewal_type", "VARCHAR(20) NOT NULL DEFAULT 'MANUAL'")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "auto_renew", "BOOLEAN NOT NULL DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "credit_reset", "VARCHAR(20) NOT NULL DEFAULT 'CYCLE'")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "purchase_date", "DATE")
    _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "tool_cost", "NUMERIC(12,2)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_renewal_type ON it_portal_tool_credentials(renewal_type)"))
    if credit_enabled_is_new:
        # One-time backfill, only on the deploy that introduces the column:
        # the only existing signal that an account was actually being
        # tracked for credits is that it already has a rate configured.
        # Never re-run (would stamp over a manual override made later).
        conn.execute(
            text(
                """
                UPDATE it_portal_tool_credentials
                SET credit_enabled = TRUE
                WHERE id IN (
                    SELECT DISTINCT credential_id FROM tool_credit_rates
                    WHERE credential_id IS NOT NULL
                )
                """
            )
        )
        # Seed tool_cost from whatever rate was already configured so
        # existing credit-tracked accounts show a sensible Cost right away.
        conn.execute(
            text(
                """
                UPDATE it_portal_tool_credentials
                SET tool_cost = (
                    SELECT package_rupees FROM tool_credit_rates
                    WHERE tool_credit_rates.credential_id = it_portal_tool_credentials.id
                    ORDER BY effective_from DESC, id DESC
                    LIMIT 1
                )
                WHERE credit_enabled = TRUE AND tool_cost IS NULL
                """
            )
        )
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "external_event_id", "VARCHAR(160)")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "generation_id", "VARCHAR(160)")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "request_id", "VARCHAR(160)")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "fingerprint", "VARCHAR(160)")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "source", "VARCHAR(80)")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "schema_version", "INTEGER")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "confidence", "DOUBLE PRECISION")
    # Task/Client Mapping (see utils/task_gate.py, utils/client_gate.py) -
    # mirrors generation_records.linked_task_id/linked_client_id below.
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "linked_task_id", "INTEGER")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "linked_task_name", "VARCHAR(255)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_linked_task_id ON it_portal_tool_usage_events(linked_task_id)"))
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "linked_client_id", "INTEGER")
    _pg_add_column_if_missing(conn, "it_portal_tool_usage_events", "linked_client_name", "VARCHAR(255)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_linked_client_id ON it_portal_tool_usage_events(linked_client_id)"))
    _pg_add_column_if_missing(conn, "group_chat_messages", "attachments_json", "JSON")
    _pg_add_column_if_missing(conn, "group_chat_messages", "mentions_json", "JSON")
    _pg_add_column_if_missing(conn, "group_chat_messages", "forward_metadata_json", "JSON")
    _pg_add_column_if_missing(conn, "group_chat_messages", "deleted_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "group_chat_messages", "reply_to_message_id", "INTEGER")
    _pg_add_column_if_missing(conn, "direct_messages", "deleted_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "direct_messages", "reply_to_message_id", "INTEGER")
    _pg_add_column_if_missing(conn, "direct_messages", "forward_metadata_json", "JSON")
    _pg_add_column_if_missing(conn, "task_comments", "attachments_json", "JSON")
    _pg_add_column_if_missing(conn, "tasks", "workflow_enabled", "BOOLEAN DEFAULT FALSE")
    _pg_add_column_if_missing(conn, "tasks", "workflow_status", "VARCHAR")
    _pg_add_column_if_missing(conn, "tasks", "current_stage_id", "INTEGER")
    _pg_add_column_if_missing(conn, "tasks", "current_stage_order", "INTEGER")
    _pg_add_column_if_missing(conn, "tasks", "current_stage_title", "VARCHAR")
    _pg_add_column_if_missing(conn, "tasks", "final_approval_required", "BOOLEAN DEFAULT FALSE")
    # Designated approver(s) for a plain (non-workflow) task - see
    # Task.approver_ids_json's docstring in models_new.py.
    _pg_add_column_if_missing(conn, "tasks", "approver_ids_json", "JSON")
    _pg_add_column_if_missing(conn, "task_comments", "stage_id", "INTEGER")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_is_deleted ON users(is_deleted)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_session_revoked_at ON users(session_revoked_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS user_roles (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                role VARCHAR(80) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_user_roles_user_role UNIQUE (user_id, role)
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_user_id ON user_roles(user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_role ON user_roles(role)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_created_at ON user_roles(created_at)"))

    # Per-user grants for deny-by-default sidebar sections (RMW Data,
    # Buffer) -- see services/feature_access_service.py. Creating the table
    # empty IS the deny-by-default rollout: no rows means no non-admin sees
    # either section until an admin grants it in Admin Queue -> Section
    # Access. Admins bypass the table, so nobody can lock themselves out.
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS user_feature_access (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                feature VARCHAR(80) NOT NULL,
                granted_by INTEGER REFERENCES users(id),
                granted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_user_feature_access_user_feature UNIQUE (user_id, feature)
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_user_id ON user_feature_access(user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_feature ON user_feature_access(feature)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_granted_at ON user_feature_access(granted_at)"))
    conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_user_feature_access_feature_user_id "
            "ON user_feature_access(feature, user_id)"
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_role_user_id ON user_roles(role, user_id)"))
    conn.execute(
        text(
            """
            INSERT INTO user_roles (user_id, role, created_at)
            SELECT id, 'admin', CURRENT_TIMESTAMP
            FROM users
            WHERE is_admin = TRUE
            ON CONFLICT (user_id, role) DO NOTHING
            """
        )
    )
    conn.execute(
        text(
            """
            INSERT INTO user_roles (user_id, role, created_at)
            SELECT users.id, LOWER(TRIM(role_value)), CURRENT_TIMESTAMP
            FROM users
            CROSS JOIN LATERAL jsonb_array_elements_text(
                CASE
                    WHEN jsonb_typeof(users.roles_json::jsonb) = 'array' THEN users.roles_json::jsonb
                    ELSE '[]'::jsonb
                END
            ) AS role_value
            WHERE users.roles_json IS NOT NULL
              AND TRIM(role_value) <> ''
            ON CONFLICT (user_id, role) DO NOTHING
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS pending_password_changes (
                id SERIAL PRIMARY KEY,
                approval_request_id INTEGER NOT NULL UNIQUE REFERENCES user_approval_requests(id),
                user_id INTEGER NOT NULL REFERENCES users(id),
                password_hash TEXT NOT NULL,
                status VARCHAR NOT NULL DEFAULT 'pending',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP,
                consumed_at TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_request ON pending_password_changes(approval_request_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_user_id ON pending_password_changes(user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_status ON pending_password_changes(status)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_status_created ON pending_password_changes(status, created_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS notification_outbox (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                event_type VARCHAR(120) NOT NULL,
                payload_json JSON NOT NULL,
                status VARCHAR(40) NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 10,
                last_error TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                next_attempt_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                dispatched_at TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_user_id ON notification_outbox(user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_event_type ON notification_outbox(event_type)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_status ON notification_outbox(status)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_created_at ON notification_outbox(created_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_next_attempt_at ON notification_outbox(next_attempt_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_status_next_attempt ON notification_outbox(status, next_attempt_at)"))
    conn.execute(
        text(
            """
            WITH ranked AS (
                SELECT
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY user_id, request_type
                        ORDER BY created_at DESC NULLS LAST, id DESC
                    ) AS rn
                FROM user_approval_requests
                WHERE status = 'pending'
            )
            UPDATE user_approval_requests target
            SET
                status = 'rejected',
                reviewed_at = CURRENT_TIMESTAMP,
                review_notes = COALESCE(review_notes, 'Superseded duplicate pending request during migration')
            FROM ranked
            WHERE target.id = ranked.id
              AND ranked.rn > 1
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_user_approval_pending_user_type
            ON user_approval_requests(user_id, request_type)
            WHERE status = 'pending'
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_linked_credential_id ON it_portal_tool_credentials(linked_credential_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_external_event_id ON it_portal_tool_usage_events(external_event_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_generation_id ON it_portal_tool_usage_events(generation_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_request_id ON it_portal_tool_usage_events(request_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_fingerprint ON it_portal_tool_usage_events(fingerprint)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_source ON it_portal_tool_usage_events(source)"))
    # Round 11 (PERF-R11-B3-08): the Kling history-owner rule reads one account's events in a
    # 60-day window - (credential_id, created_at) lets it seek instead of scanning the account.
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_credential_created "
                      "ON it_portal_tool_usage_events(credential_id, created_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_projects (
                id SERIAL PRIMARY KEY,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name VARCHAR(200) NOT NULL,
                normalized_name VARCHAR(200) NOT NULL,
                description TEXT,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP
            )
            """
        )
    )
    _pg_add_column_if_missing(conn, "generation_projects", "description", "TEXT")
    _pg_add_column_if_missing(conn, "generation_projects", "created_by", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_projects", "updated_by", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_projects", "archived_at", "TIMESTAMP")
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_projects_owner_normalized_name_active
            ON generation_projects(owner_user_id, normalized_name)
            WHERE archived_at IS NULL
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_projects_owner_updated_at ON generation_projects(owner_user_id, updated_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_projects_archived_at ON generation_projects(archived_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_recovery_audits (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(40) NOT NULL DEFAULT 'kling',
                action_type VARCHAR(40) NOT NULL,
                requested_by_admin_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                date_from DATE NOT NULL,
                date_to DATE NOT NULL,
                kling_count INTEGER NOT NULL DEFAULT 0,
                database_count INTEGER NOT NULL DEFAULT 0,
                missing_count INTEGER NOT NULL DEFAULT 0,
                imported_count INTEGER NOT NULL DEFAULT 0,
                duplicate_count INTEGER NOT NULL DEFAULT 0,
                status VARCHAR(40) NOT NULL DEFAULT 'started',
                filters_json JSON,
                report_json JSON,
                error_message TEXT,
                started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                completed_at TIMESTAMP,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    _pg_add_column_if_missing(conn, "generation_recovery_audits", "filters_json", "JSON")
    _pg_add_column_if_missing(conn, "generation_recovery_audits", "report_json", "JSON")
    _pg_add_column_if_missing(conn, "generation_recovery_audits", "error_message", "TEXT")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_admin_created_at ON generation_recovery_audits(requested_by_admin_id, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_provider_action_created_at ON generation_recovery_audits(provider, action_type, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_date_range_created_at ON generation_recovery_audits(date_from, date_to, created_at DESC)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_records (
                id SERIAL PRIMARY KEY,
                provider VARCHAR(40) NOT NULL DEFAULT 'kling',
                provider_task_id VARCHAR(160),
                provider_generation_id VARCHAR(160),
                canonical_asset_url TEXT,
                canonical_asset_key VARCHAR(255),
                prompt_text TEXT,
                model_label VARCHAR(255),
                duration_label VARCHAR(80),
                resolution_label VARCHAR(80),
                credits_burned DOUBLE PRECISION,
                ingestion_source VARCHAR(40) NOT NULL DEFAULT 'captured',
                capture_status VARCHAR(40) NOT NULL DEFAULT 'active',
                owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                ownership_status VARCHAR(40) NOT NULL DEFAULT 'unknown',
                ownership_source VARCHAR(80),
                ownership_notes TEXT,
                assigned_by_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                assigned_at TIMESTAMP,
                project_id INTEGER REFERENCES generation_projects(id) ON DELETE SET NULL,
                source_usage_event_id INTEGER REFERENCES it_portal_tool_usage_events(id) ON DELETE SET NULL,
                recovery_audit_id INTEGER REFERENCES generation_recovery_audits(id) ON DELETE SET NULL,
                recovered_by_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                recovered_at TIMESTAMP,
                metadata_json JSON,
                is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP
            )
            """
        )
    )
    _pg_add_column_if_missing(conn, "generation_records", "provider_generation_id", "VARCHAR(160)")
    _pg_add_column_if_missing(conn, "generation_records", "canonical_asset_url", "TEXT")
    _pg_add_column_if_missing(conn, "generation_records", "canonical_asset_key", "VARCHAR(255)")
    _pg_add_column_if_missing(conn, "generation_records", "duration_label", "VARCHAR(80)")
    _pg_add_column_if_missing(conn, "generation_records", "resolution_label", "VARCHAR(80)")
    _pg_add_column_if_missing(conn, "generation_records", "ownership_source", "VARCHAR(80)")
    _pg_add_column_if_missing(conn, "generation_records", "ownership_notes", "TEXT")
    _pg_add_column_if_missing(conn, "generation_records", "assigned_by_admin_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "assigned_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "generation_records", "source_usage_event_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "recovery_audit_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "recovered_by_admin_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "recovered_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "generation_records", "archived_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "generation_records", "is_favorite", "BOOLEAN NOT NULL DEFAULT FALSE")
    # Task Mapping (see utils/task_gate.py) - which internal Task this
    # generation was attributed to at generate-time.
    _pg_add_column_if_missing(conn, "generation_records", "linked_task_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "linked_task_name", "VARCHAR(255)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_linked_task_id ON generation_records(linked_task_id)"))
    # Client Mapping (see utils/client_gate.py) - independent admin-curated
    # client selection, alongside Task Mapping above.
    _pg_add_column_if_missing(conn, "generation_records", "linked_client_id", "INTEGER")
    _pg_add_column_if_missing(conn, "generation_records", "linked_client_name", "VARCHAR(255)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_linked_client_id ON generation_records(linked_client_id)"))
    if not _pg_constraint_exists(conn, "ck_generation_records_identity_present"):
        conn.execute(
            text(
                """
                ALTER TABLE generation_records
                ADD CONSTRAINT ck_generation_records_identity_present
                CHECK (
                    provider_task_id IS NOT NULL
                    OR provider_generation_id IS NOT NULL
                    OR canonical_asset_key IS NOT NULL
                )
                """
            )
        )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_task_id
            ON generation_records(provider, provider_task_id)
            WHERE provider_task_id IS NOT NULL
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_generation_id
            ON generation_records(provider, provider_generation_id)
            WHERE provider_generation_id IS NOT NULL
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_asset_key
            ON generation_records(provider, canonical_asset_key)
            WHERE canonical_asset_key IS NOT NULL
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_source_usage_event_id
            ON generation_records(source_usage_event_id)
            WHERE source_usage_event_id IS NOT NULL
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_owner_project_created_at ON generation_records(owner_user_id, project_id, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_owner_status_created_at ON generation_records(owner_user_id, ownership_status, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_project_created_at ON generation_records(project_id, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_ingestion_created_at ON generation_records(ingestion_source, created_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_favorite_created_at ON generation_records(is_favorite, created_at DESC)"))
    # RMW Data -> Kling -> account filter: the account lives in metadata_json,
    # so without this every filtered search parsed all Kling rows' JSON
    # (6-7 s in production). Same expression as kling_account_expr() in
    # routers/generation_records_router.py, so the planner uses it.
    conn.execute(text(
        "CREATE INDEX IF NOT EXISTS ix_generation_records_kling_account "
        "ON generation_records ((metadata_json ->> 'klingAccountLabel'))"
    ))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_tags (
                id SERIAL PRIMARY KEY,
                generation_id INTEGER NOT NULL REFERENCES generation_records(id) ON DELETE CASCADE,
                tag VARCHAR(80) NOT NULL,
                normalized_tag VARCHAR(80) NOT NULL,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_tags_generation_normalized
            ON generation_tags(generation_id, normalized_tag)
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_tags_normalized_tag ON generation_tags(normalized_tag)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_tags_generation_id ON generation_tags(generation_id)"))

    # Admin-editable settings (SMTP delivery for scheduled reports, etc).
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                id SERIAL PRIMARY KEY,
                key VARCHAR(80) NOT NULL UNIQUE,
                value_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_app_settings_key ON app_settings(key)"))

    # Tier 1 cost analytics: credit -> currency conversion rates, keyed by Kling account.
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS tool_credit_rates (
                id SERIAL PRIMARY KEY,
                credential_id INTEGER REFERENCES it_portal_tool_credentials(id) ON DELETE CASCADE,
                provider VARCHAR(40),
                tool_id INTEGER REFERENCES it_portal_tools(id) ON DELETE CASCADE,
                currency VARCHAR(8) NOT NULL DEFAULT 'INR',
                package_credits NUMERIC(14,4),
                package_rupees NUMERIC(14,4),
                rate_per_credit NUMERIC(12,4) NOT NULL,
                effective_from DATE NOT NULL DEFAULT CURRENT_DATE,
                effective_to DATE,
                notes TEXT,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    # Idempotent column adds (in case the table pre-dates the credential-keyed columns).
    _pg_add_column_if_missing(conn, "tool_credit_rates", "credential_id", "INTEGER")
    _pg_add_column_if_missing(conn, "tool_credit_rates", "package_credits", "NUMERIC(14,4)")
    _pg_add_column_if_missing(conn, "tool_credit_rates", "package_rupees", "NUMERIC(14,4)")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_credit_rates_credential_effective ON tool_credit_rates(credential_id, effective_from)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_credit_rates_provider_effective ON tool_credit_rates(provider, effective_from)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_credit_rates_tool_effective ON tool_credit_rates(tool_id, effective_from)"))
    # Seed a single global default rate (1 credit = 1 INR) used as fallback for
    # records with no linkable Kling account. Only inserted if no global row exists.
    conn.execute(
        text(
            """
            INSERT INTO tool_credit_rates (credential_id, provider, tool_id, currency, rate_per_credit, effective_from, notes, created_at)
            SELECT NULL, NULL, NULL, 'INR', 1.0000, CURRENT_DATE, 'Seed global fallback; edit in admin', CURRENT_TIMESTAMP
            WHERE NOT EXISTS (
                SELECT 1 FROM tool_credit_rates
                WHERE credential_id IS NULL AND provider IS NULL AND tool_id IS NULL
            )
            """
        )
    )

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_collections (
                id SERIAL PRIMARY KEY,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name VARCHAR(200) NOT NULL,
                normalized_name VARCHAR(200) NOT NULL,
                description TEXT,
                created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                archived_at TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_collections_owner_normalized_name_active
            ON generation_collections(owner_user_id, normalized_name)
            WHERE archived_at IS NULL
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_collections_owner_updated_at ON generation_collections(owner_user_id, updated_at DESC)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_collections_archived_at ON generation_collections(archived_at)"))

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_collection_members (
                id SERIAL PRIMARY KEY,
                collection_id INTEGER NOT NULL REFERENCES generation_collections(id) ON DELETE CASCADE,
                generation_id INTEGER NOT NULL REFERENCES generation_records(id) ON DELETE CASCADE,
                added_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
                added_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_collection_members_collection_generation
            ON generation_collection_members(collection_id, generation_id)
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_collection_members_collection_id ON generation_collection_members(collection_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_collection_members_generation_id ON generation_collection_members(generation_id)"))

    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_project_events (
                id SERIAL PRIMARY KEY,
                project_id INTEGER NOT NULL REFERENCES generation_projects(id) ON DELETE CASCADE,
                generation_id INTEGER REFERENCES generation_records(id) ON DELETE SET NULL,
                actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                event_type VARCHAR(40) NOT NULL,
                description TEXT,
                metadata_json JSON,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_project_events_project_created_at ON generation_project_events(project_id, created_at DESC)"))

    # ---- ChatGPT Capture & Conversation Intelligence System (see providers/chatgpt/migrations.py) ----
    ensure_chatgpt_postgres_schema(conn)

    # ---- Freepik/Magnific Generation Capture System (see providers/freepik/migrations.py) ----
    ensure_freepik_postgres_schema(conn)

    # ---- Grammarly Docs Session Capture System (see providers/grammarly_docs/migrations.py) ----
    ensure_grammarly_docs_postgres_schema(conn)

    # ---- HeyGen Generation Capture System (see providers/heygen/migrations.py) ----
    ensure_heygen_postgres_schema(conn)

    # ---- Higgsfield Generation Capture System (see providers/higgsfield/migrations.py) ----
    ensure_higgsfield_postgres_schema(conn)

    # ---- Envato Generation Capture System (see providers/envato/migrations.py) ----
    ensure_envato_postgres_schema(conn)

    # ---- ElevenLabs Generation Capture System (see providers/elevenlabs/migrations.py) ----
    ensure_elevenlabs_postgres_schema(conn)

    # ---- Flow Generation Capture System (see providers/flow/migrations.py) ----
    ensure_flow_postgres_schema(conn)

    # Account (credential) lookups on every tool's tables. The models declare
    # credential_id index=True, but these tables were created by hand-written
    # CREATE TABLE in their provider migrations, which left the index out.
    for table in ("freepik_capture_events", "freepik_capture_health", "freepik_recovery_audits",
                  "envato_capture_events", "envato_capture_health", "envato_recovery_audits"):
        if _table_exists(conn, table):
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{table}_credential_id ON {table}(credential_id)"))

    _ensure_card_admin_columns(conn)

    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_workflow_enabled ON tasks(workflow_enabled)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_workflow_status ON tasks(workflow_status)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_current_stage_order ON tasks(current_stage_order)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_comments_stage_id ON task_comments(stage_id)"))
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_tasks_active_creator_status_updated
            ON tasks(creator_id, status, updated_at DESC)
            WHERE is_deleted = FALSE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_tasks_active_submitted_by_updated
            ON tasks(submitted_by, updated_at DESC)
            WHERE is_deleted = FALSE AND submitted_by IS NOT NULL
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_task_participants_active_user_task
            ON task_participants(user_id, task_id)
            WHERE is_active = TRUE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_task_participants_active_task_user
            ON task_participants(task_id, user_id)
            WHERE is_active = TRUE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_task_participants_unread_user_task
            ON task_participants(user_id, task_id)
            WHERE is_active = TRUE AND is_read = FALSE AND role <> 'creator'
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_views_user_task ON task_views(user_id, task_id)"))
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_task_forwards_task_created_id
            ON task_forwards(task_id, created_at, id)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_group_chat_members_active_user_group
            ON group_chat_members(user_id, group_id)
            WHERE is_active = TRUE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_group_chat_members_active_group_user
            ON group_chat_members(group_id, user_id)
            WHERE is_active = TRUE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_group_chats_active_last_message_id
            ON group_chats(last_message_at DESC, id DESC)
            WHERE is_archived = FALSE
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_direct_messages_sender_created
            ON direct_messages(sender_id, created_at DESC, id DESC)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_direct_messages_recipient_created
            ON direct_messages(recipient_id, created_at DESC, id DESC)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS chat_message_read_receipts (
                id SERIAL PRIMARY KEY,
                message_scope VARCHAR(20) NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id),
                delivered_at TIMESTAMP,
                seen_at TIMESTAMP
            )
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_message_read_receipts_scope_message_user
            ON chat_message_read_receipts(message_scope, message_id, user_id)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_scope_message
            ON chat_message_read_receipts(message_scope, message_id)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_user_scope
            ON chat_message_read_receipts(user_id, message_scope)
            """
        )
    )
    _pg_add_column_if_missing(conn, "chat_message_read_receipts", "delivered_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "chat_message_read_receipts", "seen_at", "TIMESTAMP")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_delivered_at ON chat_message_read_receipts(delivered_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_seen_at ON chat_message_read_receipts(seen_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS chat_message_reactions (
                id SERIAL PRIMARY KEY,
                message_scope VARCHAR(20) NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL REFERENCES users(id),
                emoji VARCHAR(32) NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_message_reactions_scope_message_user ON chat_message_reactions(message_scope, message_id, user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_scope_message ON chat_message_reactions(message_scope, message_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_user_scope ON chat_message_reactions(user_id, message_scope)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_emoji ON chat_message_reactions(emoji)"))
    # Pinned messages + per-user thread mutes (see utils/chat_threads.py).
    _pg_add_column_if_missing(conn, "group_chat_messages", "pinned_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "group_chat_messages", "pinned_by", "INTEGER")
    _pg_add_column_if_missing(conn, "direct_messages", "pinned_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "direct_messages", "pinned_by", "INTEGER")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_messages_pinned_at ON group_chat_messages(pinned_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_pinned_at ON direct_messages(pinned_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS chat_thread_mutes (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                message_scope VARCHAR(20) NOT NULL,
                thread_id INTEGER NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_thread_mutes_user_scope_thread ON chat_thread_mutes(user_id, message_scope, thread_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_thread_mutes_user_id ON chat_thread_mutes(user_id)"))
    conn.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_task_stage_assignees_user_id
            ON task_stage_assignees(user_id)
            """
        )
    )
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS it_portal_tool_mailboxes (
                id SERIAL PRIMARY KEY,
                tool_id INTEGER NOT NULL UNIQUE REFERENCES it_portal_tools(id) ON DELETE CASCADE,
                email_address VARCHAR(255) NOT NULL,
                app_password_encrypted TEXT NOT NULL,
                otp_sender_filter VARCHAR(255),
                otp_subject_pattern VARCHAR(255),
                otp_regex VARCHAR(255) NOT NULL DEFAULT '\\b(\\d{4,8})\\b',
                auth_link_pattern VARCHAR(255),
                auth_link_host VARCHAR(255),
                created_by INTEGER REFERENCES users(id),
                updated_by INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_mailboxes_tool_id ON it_portal_tool_mailboxes(tool_id)"))
    _pg_add_column_if_missing(conn, "it_portal_tool_mailboxes", "auth_link_pattern", "VARCHAR(255)")
    _pg_add_column_if_missing(conn, "it_portal_tool_mailboxes", "auth_link_host", "VARCHAR(255)")
    _pg_add_column_if_missing(conn, "it_portal_tool_mailboxes", "mailboxes_json", "JSON")
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS department_directory (
                id SERIAL PRIMARY KEY,
                name VARCHAR(120) NOT NULL UNIQUE,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_by INTEGER REFERENCES users(id),
                updated_by INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_department_directory_name ON department_directory(name)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_department_directory_is_active ON department_directory(is_active)"))
    _seed_departments(conn)
    _seed_default_tools(conn)
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS generation_clients (
                id SERIAL PRIMARY KEY,
                name VARCHAR(200) NOT NULL UNIQUE,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_by INTEGER REFERENCES users(id),
                updated_by INTEGER REFERENCES users(id),
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_clients_name ON generation_clients(name)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_clients_is_active ON generation_clients(is_active)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                id SERIAL PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                endpoint TEXT NOT NULL,
                p256dh TEXT NOT NULL,
                auth TEXT NOT NULL,
                expiration_time TIMESTAMP,
                user_agent TEXT,
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW(),
                last_success_at TIMESTAMP,
                last_failure_at TIMESTAMP,
                failure_reason TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE
            )
            """
        )
    )
    conn.execute(
        text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'uq_web_push_subscriptions_endpoint'
                ) THEN
                    ALTER TABLE web_push_subscriptions
                    ADD CONSTRAINT uq_web_push_subscriptions_endpoint UNIQUE (endpoint);
                END IF;
            END
            $$;
            """
        )
    )
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "expiration_time", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "user_agent", "TEXT")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "updated_at", "TIMESTAMP DEFAULT NOW()")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "last_success_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "last_failure_at", "TIMESTAMP")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "failure_reason", "TEXT")
    _pg_add_column_if_missing(conn, "web_push_subscriptions", "is_active", "BOOLEAN DEFAULT TRUE")
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_user_id ON web_push_subscriptions(user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_is_active ON web_push_subscriptions(is_active)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_created_at ON web_push_subscriptions(created_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_updated_at ON web_push_subscriptions(updated_at)"))

    # ---- Report distribution layer ----
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS saved_reports (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                definition_json JSON NOT NULL,
                html_snapshot TEXT,
                owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                department VARCHAR(255),
                version INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP DEFAULT NOW(),
                updated_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_saved_reports_owner ON saved_reports(owner_user_id)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_saved_reports_created_at ON saved_reports(created_at)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS report_schedules (
                id SERIAL PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                definition_json JSON NOT NULL,
                cadence VARCHAR(20) NOT NULL DEFAULT 'weekly',
                hour_utc INTEGER NOT NULL DEFAULT 8,
                weekday INTEGER,
                day_of_month INTEGER,
                recipients_json JSON,
                formats_json JSON,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                next_run_at TIMESTAMP,
                last_run_at TIMESTAMP,
                last_status VARCHAR(40),
                created_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_report_schedules_next_run ON report_schedules(next_run_at)"))
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_report_schedules_active ON report_schedules(active)"))
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS report_audit_log (
                id SERIAL PRIMARY KEY,
                report_id INTEGER,
                schedule_id INTEGER,
                action VARCHAR(40) NOT NULL,
                format VARCHAR(20),
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                detail TEXT,
                created_at TIMESTAMP DEFAULT NOW()
            )
            """
        )
    )
    conn.execute(text("CREATE INDEX IF NOT EXISTS ix_report_audit_created_at ON report_audit_log(created_at)"))

    # Google Sheet edit history (apps-script/Code.gs -> POST /api/sheet-activity).
    # SQLite gets this table from create_all() off models_new.SheetActivity.
    conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS sheet_activity (
                id SERIAL PRIMARY KEY,
                event_id VARCHAR(64) NOT NULL UNIQUE,
                timestamp TIMESTAMP NOT NULL,
                received_at TIMESTAMP NOT NULL DEFAULT NOW(),
                user_email VARCHAR(320),
                spreadsheet_id VARCHAR(128) NOT NULL,
                sheet_name VARCHAR(255),
                range_a1 VARCHAR(64),
                "row" INTEGER,
                "column" INTEGER,
                num_rows INTEGER,
                num_columns INTEGER,
                change_type VARCHAR(24) NOT NULL,
                old_value TEXT,
                new_value TEXT,
                formula TEXT,
                is_multi_cell BOOLEAN NOT NULL DEFAULT FALSE,
                truncated BOOLEAN NOT NULL DEFAULT FALSE,
                source VARCHAR(20) NOT NULL DEFAULT 'webhook'
            )
            """
        )
    )
    # Sheets section tables come from create_all() off models_new. These
    # ALTERs only matter where tracked_sheets / request_events already existed
    # before sheet types were added; on a fresh database they are no-ops.
    if _table_exists(conn, "tracked_sheets"):
        _pg_add_column_if_missing(conn, "tracked_sheets", "sheet_type",
                                  "VARCHAR(32) NOT NULL DEFAULT 'content_workflow'")
        _pg_add_column_if_missing(conn, "tracked_sheets", "source_spreadsheet_id", "VARCHAR(128)")
        _pg_add_column_if_missing(conn, "tracked_sheets", "source_url", "TEXT")
    if _table_exists(conn, "tracked_sheet_members"):
        # Per-sheet button permissions (Admin Queue -> Sheet Access). Existing
        # members keep what they had: open + Google link on, settings off.
        _pg_add_column_if_missing(conn, "tracked_sheet_members", "can_open", "BOOLEAN NOT NULL DEFAULT TRUE")
        _pg_add_column_if_missing(conn, "tracked_sheet_members", "can_open_google", "BOOLEAN NOT NULL DEFAULT TRUE")
        _pg_add_column_if_missing(conn, "tracked_sheet_members", "can_edit_settings", "BOOLEAN NOT NULL DEFAULT FALSE")
    if _table_exists(conn, "request_events") and _table_exists(conn, "keywords"):
        _pg_add_column_if_missing(conn, "request_events", "keyword_id",
                                  "INTEGER REFERENCES keywords(id) ON DELETE CASCADE")
        # Only when still NOT NULL: an ALTER locks the whole table even when
        # there is nothing to change, and this used to run on every deploy.
        if _pg_column_is_not_null(conn, "request_events", "request_id"):
            conn.execute(text("ALTER TABLE request_events ALTER COLUMN request_id DROP NOT NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_request_events_keyword_id ON request_events(keyword_id)"))

    for index_sql in (
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_timestamp ON sheet_activity(timestamp)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_received_at ON sheet_activity(received_at)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_user_email ON sheet_activity(user_email)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_sheet_name ON sheet_activity(sheet_name)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_change_type ON sheet_activity(change_type)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_spreadsheet_id ON sheet_activity(spreadsheet_id)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_sheet_timestamp ON sheet_activity(sheet_name, timestamp)",
        "CREATE INDEX IF NOT EXISTS ix_sheet_activity_user_timestamp ON sheet_activity(user_email, timestamp)",
    ):
        conn.execute(text(index_sql))

    # Buffer self-upload tags - added after buffer_self_uploads first
    # shipped (create_all() only creates tables that don't exist yet, so an
    # already-existing table needs this explicit ALTER to pick up a column
    # added to the model later; see models_new.py's BufferSelfUpload.tags
    # for why it's a plain comma-separated string, not a normalized table).
    _pg_add_column_if_missing(conn, "buffer_self_uploads", "tags", "VARCHAR")

    # Per-stage configurable approvers - designated approvers themselves are
    # just TaskStageAssignee rows with role="approver" (no new table needed),
    # but the stage needs to know how they combine, and each approver row
    # needs to record its own approval - see models_new.py's TaskStage.
    # approval_mode / TaskStageAssignee.approved_at docstrings.
    _pg_add_column_if_missing(conn, "task_stages", "approval_mode", "VARCHAR(10) NOT NULL DEFAULT 'any'")
    _pg_add_column_if_missing(conn, "task_stage_assignees", "approved_at", "TIMESTAMP")

    # Per-browser activity counters - see routers/activity_router.py's
    # apply_activity_counters. Nullable, so adding it is metadata-only.
    if _table_exists(conn, "user_activities"):
        _pg_add_column_if_missing(conn, "user_activities", "device_counters_json", "JSON")

    # Round 9 (PERF-B4-07): the download-media push looks events up by client_event_id
    # (a teammate's push may come from another account) - it was a scan per push.
    for capture_table in ("envato_capture_events", "splice_capture_events", "epidemic_capture_events"):
        if _table_exists(conn, capture_table):
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS ix_{capture_table}_client_event_id ON {capture_table}(client_event_id)"))

    ensure_null_credential_capture_indexes(conn)

    # PERF-008 (round 10): keyed login hash for credential lookups. Nullable - existing
    # rows are hashed lazily the first time a lookup has to decrypt them.
    if _table_exists(conn, "it_portal_tool_credentials"):
        _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "login_hash", "VARCHAR(64)")
        _pg_add_column_if_missing(conn, "it_portal_tool_credentials", "login_hash_kid", "VARCHAR(8)")
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_login_hash "
                          "ON it_portal_tool_credentials (login_hash)"))


# Capture-event tables whose idempotency key is UNIQUE (provider, credential_id, client_event_id).
NULL_CREDENTIAL_CAPTURE_TABLES = (
    "conversation_capture_events", "elevenlabs_capture_events", "envato_capture_events",
    "epidemic_capture_events", "flow_capture_events", "freepik_capture_events", "grammarly_capture_events",
    "heygen_capture_events", "higgsfield_capture_events", "splice_capture_events", "suno_capture_events",
)


def ensure_null_credential_capture_indexes(conn) -> list:
    """BUG-013 (round 10): in a unique index NULLs are all distinct, so two copies of the
    same event whose account (credential_id) could not be resolved were both stored -
    11 providers. A partial unique index on (provider, client_event_id) WHERE
    credential_id IS NULL closes that; ingest already turns the resulting IntegrityError
    into "duplicate". Each table in its own savepoint: if old duplicate rows already
    exist the index can't be built - that table is skipped with a warning (next deploy
    retries) instead of failing the whole migration. Returns the tables skipped."""
    skipped = []
    for table in NULL_CREDENTIAL_CAPTURE_TABLES:
        if not _table_exists(conn, table):
            continue
        savepoint = conn.begin_nested()
        try:
            conn.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{table}_nullcred_event "
                f"ON {table} (provider, client_event_id) WHERE credential_id IS NULL"
            ))
            savepoint.commit()
        except Exception as exc:  # noqa: BLE001 - existing duplicates; reported, not fatal
            savepoint.rollback()
            skipped.append(table)
            print(f"[migrations] ux_{table}_nullcred_event not created (existing duplicate rows?): {exc}", flush=True)
    return skipped


def _migration_lock_timeout_ms() -> int:
    import os

    try:
        return max(1000, int(os.getenv("MIGRATION_LOCK_TIMEOUT_MS") or 10_000))
    except ValueError:
        return 10_000


def _is_lock_timeout(exc: Exception) -> bool:
    orig = getattr(exc, "orig", None)
    code = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return code == "55P03" or "lock timeout" in str(exc).lower()


# MNT-003 (round 10): money / credit columns -> exact NUMERIC (see database_config.Money).
MONEY_NUMERIC_COLUMNS = {
    "it_portal_tool_usage_events": ("expected_credits", "credits_before", "credits_after", "credits_burned"),
    "generation_records": ("credits_burned", "admin_credits"),
    "tool_credit_balance_snapshots": ("total_credits", "membership_credits", "topup_credits", "bonus_credits",
                                      "period_total_credits", "period_spent_credits", "soonest_expiry_credits"),
    "ranking_runs": ("cost",),
    "claude_code_requests": ("cost_usd",),
    "cursor_usage_events": ("cost_cents",),
    "envato_generations": ("credits_badge",),
    "figma_prompts": ("credits_used", "credit_cost"),
    "freepik_generations": ("credits_charged", "credits_estimated", "unlimited_credits"),
    "heygen_generations": ("credits_before", "credits_after", "credits_used"),
    "higgsfield_generations": ("credits_before", "credits_after", "credits_used", "credits_refunded"),
}


def ensure_money_numeric_columns(engine) -> dict:
    """MNT-003 (round 10): turn the Float (double precision) money / credit columns into
    exact NUMERIC. Existing values are rounded to 6 decimals once (drops float noise such
    as 0.30000000000000004). Each table is ONE ALTER (one rewrite) in its OWN short
    transaction with lock_timeout: a busy table is skipped and retried on the next deploy
    instead of stalling the API; a table already converted is skipped (idempotent). The
    rewrite holds that table's lock while it runs - on a large table, deploy in a quiet
    hour. Returns {"converted": [...], "skipped": {table: reason}}."""
    result = {"converted": [], "skipped": {}}
    if engine.dialect.name != "postgresql":
        return result
    timeout_ms = _migration_lock_timeout_ms()
    for table, columns in MONEY_NUMERIC_COLUMNS.items():
        try:
            with engine.begin() as conn:
                types = dict(conn.execute(text(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = :t"
                ), {"t": table}).fetchall())
                todo = [c for c in columns if types.get(c) == "double precision"]
                if not todo:
                    continue
                conn.execute(text(f"SET LOCAL lock_timeout = '{int(timeout_ms)}ms'"))
                conn.execute(text(
                    f'ALTER TABLE "{table}" '
                    + ", ".join(f'ALTER COLUMN "{c}" TYPE NUMERIC USING round("{c}"::numeric, 6)' for c in todo)
                ))
            result["converted"].append(f"{table}({', '.join(todo)})")
        except Exception as exc:  # noqa: BLE001 - busy / blocked by a view: next deploy retries
            reason = "busy (lock timeout)" if _is_lock_timeout(exc) else exc.__class__.__name__
            result["skipped"][table] = reason
            print(f"[migrations] {table}: money columns not converted to NUMERIC yet ({reason}): {exc}", flush=True)
    if result["converted"]:
        print(f"[migrations] money columns now exact NUMERIC: {'; '.join(result['converted'])}", flush=True)
    return result


def _run_postgres_schema_with_lock_timeout(engine, attempts: int = 3) -> None:
    """Round 9 (REL-B6-10): the whole migration is one transaction while the old
    workers keep serving. With no lock_timeout an ALTER waiting behind one long
    transaction queued EVERY later query on that table behind it (full API stall).
    Now each lock wait gives up after MIGRATION_LOCK_TIMEOUT_MS (default 10 s) and
    the migration - all steps are 'if missing', so idempotent - is retried."""
    import time as _time

    from sqlalchemy.exc import OperationalError

    timeout_ms = _migration_lock_timeout_ms()
    for attempt in range(1, attempts + 1):
        try:
            with engine.begin() as conn:
                conn.execute(text(f"SET LOCAL lock_timeout = '{int(timeout_ms)}ms'"))
                event.listen(conn, "before_cursor_execute", _skip_existing_index, retval=True)
                try:
                    _ensure_postgres_schema(conn)
                finally:
                    event.remove(conn, "before_cursor_execute", _skip_existing_index)
            return
        except OperationalError as exc:
            if attempt < attempts and _is_lock_timeout(exc):
                print(f"[migrations] a table was busy (lock timeout) - retrying ({attempt}/{attempts - 1})")
                _time.sleep(5 * attempt)
                continue
            raise


def ensure_operational_schema(engine) -> None:
    """Best-effort additive migrations for existing SQLite databases."""
    if engine.dialect.name == "postgresql":
        _run_postgres_schema_with_lock_timeout(engine)
        ensure_money_numeric_columns(engine)  # MNT-003 (round 10): one short transaction per table
        _drop_unused_indexes(engine)
        return

    if engine.dialect.name != "sqlite":
        return

    with engine.begin() as conn:
        if _table_exists(conn, "users"):
            user_cols = _table_columns(conn, "users")
            if "employee_id" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN employee_id VARCHAR"))
            if "roles_json" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN roles_json JSON"))
            if "is_admin" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN DEFAULT 0"))
            if "is_deleted" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN is_deleted BOOLEAN DEFAULT 0"))
            if "approved_by" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN approved_by INTEGER"))
            if "approved_at" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN approved_at DATETIME"))
            if "rejection_reason" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN rejection_reason TEXT"))
            if "deleted_reason" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN deleted_reason TEXT"))
            if "deleted_at" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN deleted_at DATETIME"))
            if "deleted_by" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN deleted_by INTEGER"))
            if "session_revoked_at" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN session_revoked_at DATETIME"))
            if "enforce_active_task_policy" not in user_cols:
                conn.execute(text("ALTER TABLE users ADD COLUMN enforce_active_task_policy BOOLEAN NOT NULL DEFAULT 0"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_employee_id ON users(employee_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_is_deleted ON users(is_deleted)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_session_revoked_at ON users(session_revoked_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS user_roles (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    role VARCHAR(80) NOT NULL,
                    created_at DATETIME,
                    UNIQUE(user_id, role),
                    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_user_id ON user_roles(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_role ON user_roles(role)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_created_at ON user_roles(created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_roles_role_user_id ON user_roles(role, user_id)"))

        # SQLite twin of the tracked_sheet_members ALTERs in _ensure_postgres_schema().
        if _table_exists(conn, "tracked_sheet_members"):
            member_cols = _table_columns(conn, "tracked_sheet_members")
            for col, ddl in (
                ("can_open", "BOOLEAN NOT NULL DEFAULT 1"),
                ("can_open_google", "BOOLEAN NOT NULL DEFAULT 1"),
                ("can_edit_settings", "BOOLEAN NOT NULL DEFAULT 0"),
            ):
                if col not in member_cols:
                    conn.execute(text(f"ALTER TABLE tracked_sheet_members ADD COLUMN {col} {ddl}"))

        # Per-user grants for deny-by-default sidebar sections -- SQLite twin
        # of the PostgreSQL block in _ensure_postgres_schema().
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS user_feature_access (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    feature VARCHAR(80) NOT NULL,
                    granted_by INTEGER,
                    granted_at DATETIME,
                    UNIQUE(user_id, feature),
                    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
                    FOREIGN KEY(granted_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_user_id ON user_feature_access(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_feature ON user_feature_access(feature)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_feature_access_granted_at ON user_feature_access(granted_at)"))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_user_feature_access_feature_user_id "
                "ON user_feature_access(feature, user_id)"
            )
        )
        conn.execute(
            text(
                """
                INSERT OR IGNORE INTO user_roles (user_id, role, created_at)
                SELECT id, 'admin', CURRENT_TIMESTAMP
                FROM users
                WHERE is_admin = 1
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT OR IGNORE INTO user_roles (user_id, role, created_at)
                SELECT users.id, LOWER(TRIM(json_each.value)), CURRENT_TIMESTAMP
                FROM users, json_each(users.roles_json)
                WHERE users.roles_json IS NOT NULL
                  AND json_valid(users.roles_json)
                  AND TRIM(json_each.value) <> ''
                """
            )
        )
        if _table_exists(conn, "user_approval_requests"):
            conn.execute(
                text(
                    """
                    UPDATE user_approval_requests
                    SET
                        status = 'rejected',
                        reviewed_at = CURRENT_TIMESTAMP,
                        review_notes = COALESCE(review_notes, 'Superseded duplicate pending request during migration')
                    WHERE status = 'pending'
                      AND id NOT IN (
                          SELECT keep_id
                          FROM (
                              SELECT
                                  MAX(id) AS keep_id
                              FROM user_approval_requests
                              WHERE status = 'pending'
                              GROUP BY user_id, request_type
                          )
                      )
                    """
                )
            )
            conn.execute(
                text(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS ux_user_approval_pending_user_type
                    ON user_approval_requests(user_id, request_type)
                    WHERE status = 'pending'
                    """
                )
            )

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS department_directory (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(120) NOT NULL UNIQUE,
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    created_by INTEGER,
                    updated_by INTEGER,
                    created_at DATETIME,
                    updated_at DATETIME,
                    FOREIGN KEY(created_by) REFERENCES users (id),
                    FOREIGN KEY(updated_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_department_directory_name ON department_directory(name)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_department_directory_is_active ON department_directory(is_active)"))
        _seed_departments(conn)
        _seed_default_tools(conn)

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS generation_clients (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR(200) NOT NULL UNIQUE,
                    is_active BOOLEAN NOT NULL DEFAULT 1,
                    created_by INTEGER,
                    updated_by INTEGER,
                    created_at DATETIME,
                    updated_at DATETIME,
                    FOREIGN KEY(created_by) REFERENCES users (id),
                    FOREIGN KEY(updated_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_clients_name ON generation_clients(name)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_clients_is_active ON generation_clients(is_active)"))

        if _table_exists(conn, "tasks"):
            task_cols = _table_columns(conn, "tasks")
            add_columns = {
                "task_id_project_hex": "VARCHAR",
                "task_id_customer_hex": "VARCHAR",
                "project_id": "VARCHAR",
                "project_id_raw": "VARCHAR",
                "project_id_hex": "VARCHAR",
                "current_assignee_ids_json": "JSON",
                "submitted_at": "DATETIME",
                "submitted_by": "INTEGER",
                "task_version": "INTEGER DEFAULT 1",
                "result_version": "INTEGER DEFAULT 0",
                "task_edit_locked": "BOOLEAN DEFAULT 0",
                "result_edit_locked": "BOOLEAN DEFAULT 1",
                "result_text": "TEXT",
                "workflow_enabled": "BOOLEAN DEFAULT 0",
                "workflow_status": "VARCHAR",
                "current_stage_id": "INTEGER",
                "current_stage_order": "INTEGER",
                "current_stage_title": "VARCHAR",
                "final_approval_required": "BOOLEAN DEFAULT 0",
                "approver_ids_json": "JSON",
            }
            for column, sql_type in add_columns.items():
                if column not in task_cols:
                    conn.execute(text(f"ALTER TABLE tasks ADD COLUMN {column} {sql_type}"))

            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_project_id ON tasks(project_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_workflow_enabled ON tasks(workflow_enabled)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_workflow_status ON tasks(workflow_status)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tasks_current_stage_order ON tasks(current_stage_order)"))

        if _table_exists(conn, "task_comments"):
            comment_cols = _table_columns(conn, "task_comments")
            if "comment_type" not in comment_cols:
                conn.execute(text("ALTER TABLE task_comments ADD COLUMN comment_type VARCHAR DEFAULT 'general'"))
            if "stage_id" not in comment_cols:
                conn.execute(text("ALTER TABLE task_comments ADD COLUMN stage_id INTEGER"))
            if "attachments_json" not in comment_cols:
                conn.execute(text("ALTER TABLE task_comments ADD COLUMN attachments_json JSON"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_comments_stage_id ON task_comments(stage_id)"))

        if _table_exists(conn, "task_notifications"):
            notif_cols = _table_columns(conn, "task_notifications")
            if "task_number" not in notif_cols:
                conn.execute(text("ALTER TABLE task_notifications ADD COLUMN task_number VARCHAR"))
            if "project_id" not in notif_cols:
                conn.execute(text("ALTER TABLE task_notifications ADD COLUMN project_id VARCHAR"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_notifications_task_number ON task_notifications(task_number)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_notifications_project_id ON task_notifications(project_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS web_push_subscriptions (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    endpoint TEXT NOT NULL UNIQUE,
                    p256dh TEXT NOT NULL,
                    auth TEXT NOT NULL,
                    expiration_time DATETIME,
                    user_agent TEXT,
                    created_at DATETIME,
                    updated_at DATETIME,
                    last_success_at DATETIME,
                    last_failure_at DATETIME,
                    failure_reason TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        if _table_exists(conn, "web_push_subscriptions"):
            push_cols = _table_columns(conn, "web_push_subscriptions")
            if "expiration_time" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN expiration_time DATETIME"))
            if "user_agent" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN user_agent TEXT"))
            if "updated_at" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN updated_at DATETIME"))
            if "last_success_at" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN last_success_at DATETIME"))
            if "last_failure_at" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN last_failure_at DATETIME"))
            if "failure_reason" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN failure_reason TEXT"))
            if "is_active" not in push_cols:
                conn.execute(text("ALTER TABLE web_push_subscriptions ADD COLUMN is_active BOOLEAN DEFAULT 1"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_user_id ON web_push_subscriptions(user_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_is_active ON web_push_subscriptions(is_active)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_created_at ON web_push_subscriptions(created_at)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_web_push_subscriptions_updated_at ON web_push_subscriptions(updated_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS task_views (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    seen_at DATETIME,
                    FOREIGN KEY(task_id) REFERENCES tasks (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS notification_outbox (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    event_type VARCHAR(120) NOT NULL,
                    payload_json JSON NOT NULL,
                    status VARCHAR(40) NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 10,
                    last_error TEXT,
                    created_at DATETIME,
                    next_attempt_at DATETIME,
                    dispatched_at DATETIME,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_user_id ON notification_outbox(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_event_type ON notification_outbox(event_type)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_status ON notification_outbox(status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_created_at ON notification_outbox(created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_next_attempt_at ON notification_outbox(next_attempt_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_notification_outbox_status_next_attempt ON notification_outbox(status, next_attempt_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS user_approval_requests (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    request_type VARCHAR NOT NULL DEFAULT 'signup',
                    status VARCHAR NOT NULL DEFAULT 'pending',
                    payload_json JSON,
                    created_at DATETIME,
                    reviewed_at DATETIME,
                    reviewed_by INTEGER,
                    review_notes TEXT,
                    FOREIGN KEY(user_id) REFERENCES users (id),
                    FOREIGN KEY(reviewed_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_approval_requests_status ON user_approval_requests(status)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS pending_password_changes (
                    id INTEGER PRIMARY KEY,
                    approval_request_id INTEGER NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    password_hash TEXT NOT NULL,
                    status VARCHAR NOT NULL DEFAULT 'pending',
                    created_at DATETIME,
                    expires_at DATETIME,
                    consumed_at DATETIME,
                    FOREIGN KEY(approval_request_id) REFERENCES user_approval_requests (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_request ON pending_password_changes(approval_request_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_user_id ON pending_password_changes(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_status ON pending_password_changes(status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_pending_password_changes_status_created ON pending_password_changes(status, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_views_task_id ON task_views(task_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_views_user_id ON task_views(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_stage_assignees_user_id ON task_stage_assignees(user_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS task_edit_logs (
                    id INTEGER PRIMARY KEY,
                    task_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    edit_scope VARCHAR NOT NULL,
                    before_json JSON,
                    after_json JSON,
                    created_at DATETIME,
                    FOREIGN KEY(task_id) REFERENCES tasks (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_task_edit_logs_task_id ON task_edit_logs(task_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS id_sequences (
                    id INTEGER PRIMARY KEY,
                    sequence_key VARCHAR NOT NULL UNIQUE,
                    prefix VARCHAR NOT NULL,
                    year INTEGER NOT NULL,
                    next_value INTEGER NOT NULL DEFAULT 1
                )
                """
            )
        )

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS user_activities (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    date DATE NOT NULL,
                    login_time DATETIME,
                    logout_time DATETIME,
                    total_session_duration INTEGER DEFAULT 0,
                    active_time INTEGER DEFAULT 0,
                    idle_time INTEGER DEFAULT 0,
                    away_time INTEGER DEFAULT 0,
                    status VARCHAR DEFAULT 'ACTIVE',
                    last_seen DATETIME,
                    heartbeat_count INTEGER DEFAULT 0,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_activities_user_id ON user_activities(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_user_activities_date ON user_activities(date)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_user_activities_user_date ON user_activities(user_id, date)"))
        if "device_counters_json" not in _table_columns(conn, "user_activities"):
            conn.execute(text("ALTER TABLE user_activities ADD COLUMN device_counters_json JSON"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS group_chats (
                    id INTEGER PRIMARY KEY,
                    name VARCHAR NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at DATETIME,
                    updated_at DATETIME,
                    last_message_at DATETIME,
                    is_archived BOOLEAN DEFAULT 0,
                    FOREIGN KEY(created_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chats_name ON group_chats(name)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chats_created_by ON group_chats(created_by)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chats_last_message_at ON group_chats(last_message_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS group_chat_members (
                    id INTEGER PRIMARY KEY,
                    group_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role VARCHAR DEFAULT 'member',
                    joined_at DATETIME,
                    is_active BOOLEAN DEFAULT 1,
                    FOREIGN KEY(group_id) REFERENCES group_chats (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_members_group_id ON group_chat_members(group_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_members_user_id ON group_chat_members(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_members_role ON group_chat_members(role)"))
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_group_chat_members_group_user ON group_chat_members(group_id, user_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS it_portal_tool_usage_events (
                    id INTEGER PRIMARY KEY,
                    tool_id INTEGER NOT NULL,
                    credential_id INTEGER,
                    user_id INTEGER NOT NULL,
                    event_type VARCHAR NOT NULL,
                    event_date DATE NOT NULL,
                    status VARCHAR NOT NULL DEFAULT 'captured',
                    model_label VARCHAR(255),
                    duration_label VARCHAR(80),
                    resolution_label VARCHAR(80),
                    prompt_text TEXT,
                    expected_credits FLOAT,
                    credits_before FLOAT,
                    credits_after FLOAT,
                    credits_burned FLOAT,
                    external_event_id VARCHAR(160),
                    generation_id VARCHAR(160),
                    request_id VARCHAR(160),
                    fingerprint VARCHAR(160),
                    source VARCHAR(80),
                    schema_version INTEGER,
                    confidence FLOAT,
                    linked_task_id INTEGER,
                    linked_task_name VARCHAR(255),
                    linked_client_id INTEGER,
                    linked_client_name VARCHAR(255),
                    metadata_json JSON,
                    created_at DATETIME,
                    FOREIGN KEY(tool_id) REFERENCES it_portal_tools (id),
                    FOREIGN KEY(credential_id) REFERENCES it_portal_tool_credentials (id),
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_tool_id ON it_portal_tool_usage_events(tool_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_credential_id ON it_portal_tool_usage_events(credential_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_user_id ON it_portal_tool_usage_events(user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_event_type ON it_portal_tool_usage_events(event_type)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_event_date ON it_portal_tool_usage_events(event_date)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_created_at ON it_portal_tool_usage_events(created_at)"))
        if _table_exists(conn, "it_portal_tool_usage_events"):
            usage_cols = _table_columns(conn, "it_portal_tool_usage_events")
            usage_add_columns = {
                "external_event_id": "VARCHAR(160)",
                "generation_id": "VARCHAR(160)",
                "request_id": "VARCHAR(160)",
                "fingerprint": "VARCHAR(160)",
                "source": "VARCHAR(80)",
                "schema_version": "INTEGER",
                "confidence": "FLOAT",
                "linked_task_id": "INTEGER",
                "linked_task_name": "VARCHAR(255)",
                "linked_client_id": "INTEGER",
                "linked_client_name": "VARCHAR(255)",
            }
            for column, sql_type in usage_add_columns.items():
                if column not in usage_cols:
                    conn.execute(text(f"ALTER TABLE it_portal_tool_usage_events ADD COLUMN {column} {sql_type}"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_external_event_id ON it_portal_tool_usage_events(external_event_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_generation_id ON it_portal_tool_usage_events(generation_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_request_id ON it_portal_tool_usage_events(request_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_fingerprint ON it_portal_tool_usage_events(fingerprint)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_source ON it_portal_tool_usage_events(source)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_linked_task_id ON it_portal_tool_usage_events(linked_task_id)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_tool_usage_events_linked_client_id ON it_portal_tool_usage_events(linked_client_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS generation_projects (
                    id INTEGER PRIMARY KEY,
                    owner_user_id INTEGER NOT NULL,
                    name VARCHAR(200) NOT NULL,
                    normalized_name VARCHAR(200) NOT NULL,
                    description TEXT,
                    created_by INTEGER,
                    updated_by INTEGER,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    archived_at DATETIME,
                    FOREIGN KEY(owner_user_id) REFERENCES users (id) ON DELETE CASCADE,
                    FOREIGN KEY(created_by) REFERENCES users (id) ON DELETE SET NULL,
                    FOREIGN KEY(updated_by) REFERENCES users (id) ON DELETE SET NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_projects_owner_normalized_name_active
                ON generation_projects(owner_user_id, normalized_name)
                WHERE archived_at IS NULL
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_projects_owner_updated_at ON generation_projects(owner_user_id, updated_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_projects_archived_at ON generation_projects(archived_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS generation_recovery_audits (
                    id INTEGER PRIMARY KEY,
                    provider VARCHAR(40) NOT NULL DEFAULT 'kling',
                    action_type VARCHAR(40) NOT NULL,
                    requested_by_admin_id INTEGER NOT NULL,
                    date_from DATE NOT NULL,
                    date_to DATE NOT NULL,
                    kling_count INTEGER NOT NULL DEFAULT 0,
                    database_count INTEGER NOT NULL DEFAULT 0,
                    missing_count INTEGER NOT NULL DEFAULT 0,
                    imported_count INTEGER NOT NULL DEFAULT 0,
                    duplicate_count INTEGER NOT NULL DEFAULT 0,
                    status VARCHAR(40) NOT NULL DEFAULT 'started',
                    filters_json JSON,
                    report_json JSON,
                    error_message TEXT,
                    started_at DATETIME NOT NULL,
                    completed_at DATETIME,
                    created_at DATETIME NOT NULL,
                    FOREIGN KEY(requested_by_admin_id) REFERENCES users (id) ON DELETE RESTRICT
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_admin_created_at ON generation_recovery_audits(requested_by_admin_id, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_provider_action_created_at ON generation_recovery_audits(provider, action_type, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_recovery_audits_date_range_created_at ON generation_recovery_audits(date_from, date_to, created_at)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS generation_records (
                    id INTEGER PRIMARY KEY,
                    provider VARCHAR(40) NOT NULL DEFAULT 'kling',
                    provider_task_id VARCHAR(160),
                    provider_generation_id VARCHAR(160),
                    canonical_asset_url TEXT,
                    canonical_asset_key VARCHAR(255),
                    prompt_text TEXT,
                    model_label VARCHAR(255),
                    duration_label VARCHAR(80),
                    resolution_label VARCHAR(80),
                    credits_burned FLOAT,
                    ingestion_source VARCHAR(40) NOT NULL DEFAULT 'captured',
                    capture_status VARCHAR(40) NOT NULL DEFAULT 'active',
                    owner_user_id INTEGER,
                    ownership_status VARCHAR(40) NOT NULL DEFAULT 'unknown',
                    ownership_source VARCHAR(80),
                    ownership_notes TEXT,
                    assigned_by_admin_id INTEGER,
                    assigned_at DATETIME,
                    project_id INTEGER,
                    source_usage_event_id INTEGER,
                    recovery_audit_id INTEGER,
                    recovered_by_admin_id INTEGER,
                    recovered_at DATETIME,
                    metadata_json JSON,
                    created_at DATETIME NOT NULL,
                    updated_at DATETIME NOT NULL,
                    archived_at DATETIME,
                    CHECK (
                        provider_task_id IS NOT NULL
                        OR provider_generation_id IS NOT NULL
                        OR canonical_asset_key IS NOT NULL
                    ),
                    FOREIGN KEY(owner_user_id) REFERENCES users (id) ON DELETE SET NULL,
                    FOREIGN KEY(assigned_by_admin_id) REFERENCES users (id) ON DELETE SET NULL,
                    FOREIGN KEY(project_id) REFERENCES generation_projects (id) ON DELETE SET NULL,
                    FOREIGN KEY(source_usage_event_id) REFERENCES it_portal_tool_usage_events (id) ON DELETE SET NULL,
                    FOREIGN KEY(recovery_audit_id) REFERENCES generation_recovery_audits (id) ON DELETE SET NULL,
                    FOREIGN KEY(recovered_by_admin_id) REFERENCES users (id) ON DELETE SET NULL
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_task_id
                ON generation_records(provider, provider_task_id)
                WHERE provider_task_id IS NOT NULL
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_generation_id
                ON generation_records(provider, provider_generation_id)
                WHERE provider_generation_id IS NOT NULL
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_provider_asset_key
                ON generation_records(provider, canonical_asset_key)
                WHERE canonical_asset_key IS NOT NULL
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS ux_generation_records_source_usage_event_id
                ON generation_records(source_usage_event_id)
                WHERE source_usage_event_id IS NOT NULL
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_owner_project_created_at ON generation_records(owner_user_id, project_id, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_owner_status_created_at ON generation_records(owner_user_id, ownership_status, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_project_created_at ON generation_records(project_id, created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_ingestion_created_at ON generation_records(ingestion_source, created_at)"))

        if _table_exists(conn, "generation_records"):
            generation_record_cols = _table_columns(conn, "generation_records")
            # Task Mapping (see utils/task_gate.py) - which internal Task this
            # generation was attributed to at generate-time.
            if "linked_task_id" not in generation_record_cols:
                conn.execute(text("ALTER TABLE generation_records ADD COLUMN linked_task_id INTEGER"))
            if "linked_task_name" not in generation_record_cols:
                conn.execute(text("ALTER TABLE generation_records ADD COLUMN linked_task_name VARCHAR(255)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_linked_task_id ON generation_records(linked_task_id)"))
            if "linked_client_id" not in generation_record_cols:
                conn.execute(text("ALTER TABLE generation_records ADD COLUMN linked_client_id INTEGER"))
            if "linked_client_name" not in generation_record_cols:
                conn.execute(text("ALTER TABLE generation_records ADD COLUMN linked_client_name VARCHAR(255)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_generation_records_linked_client_id ON generation_records(linked_client_id)"))

        # ---- ChatGPT Capture & Conversation Intelligence System (see providers/chatgpt/migrations.py) ----
        ensure_chatgpt_sqlite_schema(conn)

        # ---- Freepik/Magnific Generation Capture System (see providers/freepik/migrations.py) ----
        ensure_freepik_sqlite_schema(conn)

        # ---- Grammarly Docs Session Capture System (see providers/grammarly_docs/migrations.py) ----
        ensure_grammarly_docs_sqlite_schema(conn)

        # ---- HeyGen Generation Capture System (see providers/heygen/migrations.py) ----
        ensure_heygen_sqlite_schema(conn)

        # ---- Higgsfield Generation Capture System (see providers/higgsfield/migrations.py) ----
        ensure_higgsfield_sqlite_schema(conn)

        # ---- Envato Generation Capture System (see providers/envato/migrations.py) ----
        ensure_envato_sqlite_schema(conn)

        # ---- ElevenLabs Generation Capture System (see providers/elevenlabs/migrations.py) ----
        ensure_elevenlabs_sqlite_schema(conn)

        # ---- Flow Generation Capture System (see providers/flow/migrations.py) ----
        ensure_flow_sqlite_schema(conn)

        _ensure_card_admin_columns(conn)

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS group_chat_messages (
                    id INTEGER PRIMARY KEY,
                    group_id INTEGER NOT NULL,
                    sender_id INTEGER NOT NULL,
                    reply_to_message_id INTEGER,
                    message TEXT NOT NULL,
                    created_at DATETIME,
                    edited_at DATETIME,
                    deleted_at DATETIME,
                    FOREIGN KEY(group_id) REFERENCES group_chats (id),
                    FOREIGN KEY(sender_id) REFERENCES users (id),
                    FOREIGN KEY(reply_to_message_id) REFERENCES group_chat_messages (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_messages_group_id ON group_chat_messages(group_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_messages_sender_id ON group_chat_messages(sender_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_messages_reply_to_message_id ON group_chat_messages(reply_to_message_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_group_chat_messages_created_at ON group_chat_messages(created_at)"))
        if _table_exists(conn, "group_chat_messages"):
            cols = _table_columns(conn, "group_chat_messages")
            if "attachments_json" not in cols:
                conn.execute(text("ALTER TABLE group_chat_messages ADD COLUMN attachments_json JSON"))
            if "mentions_json" not in cols:
                conn.execute(text("ALTER TABLE group_chat_messages ADD COLUMN mentions_json JSON"))
            if "forward_metadata_json" not in cols:
                conn.execute(text("ALTER TABLE group_chat_messages ADD COLUMN forward_metadata_json JSON"))
            if "deleted_at" not in cols:
                conn.execute(text("ALTER TABLE group_chat_messages ADD COLUMN deleted_at DATETIME"))
            if "reply_to_message_id" not in cols:
                conn.execute(text("ALTER TABLE group_chat_messages ADD COLUMN reply_to_message_id INTEGER"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS direct_messages (
                    id INTEGER PRIMARY KEY,
                    sender_id INTEGER NOT NULL,
                    recipient_id INTEGER NOT NULL,
                    reply_to_message_id INTEGER,
                    message TEXT NOT NULL,
                    created_at DATETIME,
                    edited_at DATETIME,
                    deleted_at DATETIME,
                    FOREIGN KEY(sender_id) REFERENCES users (id),
                    FOREIGN KEY(recipient_id) REFERENCES users (id),
                    FOREIGN KEY(reply_to_message_id) REFERENCES direct_messages (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_sender_id ON direct_messages(sender_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_recipient_id ON direct_messages(recipient_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_reply_to_message_id ON direct_messages(reply_to_message_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_created_at ON direct_messages(created_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_sender_created ON direct_messages(sender_id, created_at DESC, id DESC)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_direct_messages_recipient_created ON direct_messages(recipient_id, created_at DESC, id DESC)"))
        if _table_exists(conn, "direct_messages"):
            cols = _table_columns(conn, "direct_messages")
            if "attachments_json" not in cols:
                conn.execute(text("ALTER TABLE direct_messages ADD COLUMN attachments_json JSON"))
            if "deleted_at" not in cols:
                conn.execute(text("ALTER TABLE direct_messages ADD COLUMN deleted_at DATETIME"))
            if "reply_to_message_id" not in cols:
                conn.execute(text("ALTER TABLE direct_messages ADD COLUMN reply_to_message_id INTEGER"))
            if "forward_metadata_json" not in cols:
                conn.execute(text("ALTER TABLE direct_messages ADD COLUMN forward_metadata_json JSON"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS chat_message_read_receipts (
                    id INTEGER PRIMARY KEY,
                    message_scope VARCHAR(20) NOT NULL,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    delivered_at DATETIME,
                    seen_at DATETIME,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_message_read_receipts_scope_message_user ON chat_message_read_receipts(message_scope, message_id, user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_scope_message ON chat_message_read_receipts(message_scope, message_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_user_scope ON chat_message_read_receipts(user_id, message_scope)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_delivered_at ON chat_message_read_receipts(delivered_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_read_receipts_seen_at ON chat_message_read_receipts(seen_at)"))
        if _table_exists(conn, "chat_message_read_receipts"):
            cols = _table_columns(conn, "chat_message_read_receipts")
            if "delivered_at" not in cols:
                conn.execute(text("ALTER TABLE chat_message_read_receipts ADD COLUMN delivered_at DATETIME"))
            if "seen_at" not in cols:
                conn.execute(text("ALTER TABLE chat_message_read_receipts ADD COLUMN seen_at DATETIME"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS chat_message_reactions (
                    id INTEGER PRIMARY KEY,
                    message_scope VARCHAR(20) NOT NULL,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    emoji VARCHAR(32) NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_message_reactions_scope_message_user ON chat_message_reactions(message_scope, message_id, user_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_scope_message ON chat_message_reactions(message_scope, message_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_user_scope ON chat_message_reactions(user_id, message_scope)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_chat_message_reactions_emoji ON chat_message_reactions(emoji)"))

        for chat_table in ("group_chat_messages", "direct_messages"):
            if _table_exists(conn, chat_table):
                cols = _table_columns(conn, chat_table)
                if "pinned_at" not in cols:
                    conn.execute(text(f"ALTER TABLE {chat_table} ADD COLUMN pinned_at DATETIME"))
                if "pinned_by" not in cols:
                    conn.execute(text(f"ALTER TABLE {chat_table} ADD COLUMN pinned_by INTEGER"))
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS chat_thread_mutes (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    message_scope VARCHAR(20) NOT NULL,
                    thread_id INTEGER NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY(user_id) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_chat_thread_mutes_user_scope_thread ON chat_thread_mutes(user_id, message_scope, thread_id)"))

        if _table_exists(conn, "it_portal_tool_credentials"):
            credential_cols = _table_columns(conn, "it_portal_tool_credentials")
            if "backup_codes_encrypted" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN backup_codes_encrypted TEXT"))
            if "totp_secret_encrypted" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN totp_secret_encrypted TEXT"))
            if "linked_credential_id" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN linked_credential_id INTEGER"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_linked_credential_id ON it_portal_tool_credentials(linked_credential_id)"))

        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS it_portal_tool_mailboxes (
                    id INTEGER PRIMARY KEY,
                    tool_id INTEGER NOT NULL UNIQUE,
                    email_address VARCHAR(255) NOT NULL,
                    app_password_encrypted TEXT NOT NULL,
                    otp_sender_filter VARCHAR(255),
                    otp_subject_pattern VARCHAR(255),
                    otp_regex VARCHAR(255) NOT NULL DEFAULT '\\b(\\d{4,8})\\b',
                    auth_link_pattern VARCHAR(255),
                    auth_link_host VARCHAR(255),
                    created_by INTEGER,
                    updated_by INTEGER,
                    created_at DATETIME,
                    updated_at DATETIME,
                    FOREIGN KEY(tool_id) REFERENCES it_portal_tools (id),
                    FOREIGN KEY(created_by) REFERENCES users (id),
                    FOREIGN KEY(updated_by) REFERENCES users (id)
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_mailboxes_tool_id ON it_portal_tool_mailboxes(tool_id)"))
        if _table_exists(conn, "it_portal_tool_mailboxes"):
            mailbox_cols = _table_columns(conn, "it_portal_tool_mailboxes")
            if "auth_link_pattern" not in mailbox_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_mailboxes ADD COLUMN auth_link_pattern VARCHAR(255)"))
            if "auth_link_host" not in mailbox_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_mailboxes ADD COLUMN auth_link_host VARCHAR(255)"))
            if "mailboxes_json" not in mailbox_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_mailboxes ADD COLUMN mailboxes_json JSON"))
        if _table_exists(conn, "it_portal_tool_credentials"):
            credential_cols = _table_columns(conn, "it_portal_tool_credentials")
            if "login_method" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN login_method VARCHAR(40) DEFAULT 'email_password'"))
            if "renewal_date" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN renewal_date DATE"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_renewal_date ON it_portal_tool_credentials(renewal_date)"))

            # Tool Renew configuration (Admin Queue -> Tool Renew: credit
            # system on/off, renewal type, auto-renew, purchase date -- see
            # utils/tool_renewal_service.py). Backward compatible: every
            # existing row keeps behaving exactly like before (MANUAL
            # renewal, no auto-renew) until an admin opens Configure.
            credit_enabled_is_new = "credit_enabled" not in credential_cols
            if credit_enabled_is_new:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN credit_enabled BOOLEAN DEFAULT 0"))
            if "renewal_type" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN renewal_type VARCHAR(20) DEFAULT 'MANUAL'"))
            if "auto_renew" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN auto_renew BOOLEAN DEFAULT 0"))
            if "credit_reset" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN credit_reset VARCHAR(20) DEFAULT 'CYCLE'"))
            if "purchase_date" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN purchase_date DATE"))
            if "tool_cost" not in credential_cols:
                conn.execute(text("ALTER TABLE it_portal_tool_credentials ADD COLUMN tool_cost NUMERIC(12,2)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_it_portal_tool_credentials_renewal_type ON it_portal_tool_credentials(renewal_type)"))
            if credit_enabled_is_new and _table_exists(conn, "tool_credit_rates"):
                # One-time backfill, only on the boot that introduces the
                # column: the only existing signal that an account was
                # actually being tracked for credits is that it already has
                # a rate configured. Never re-run (would stamp over a
                # manual override made after this boot).
                conn.execute(
                    text(
                        """
                        UPDATE it_portal_tool_credentials
                        SET credit_enabled = 1
                        WHERE id IN (
                            SELECT DISTINCT credential_id FROM tool_credit_rates
                            WHERE credential_id IS NOT NULL
                        )
                        """
                    )
                )
                # Seed tool_cost from whatever rate was already configured so
                # existing credit-tracked accounts show a sensible Cost right
                # away instead of a blank field.
                conn.execute(
                    text(
                        """
                        UPDATE it_portal_tool_credentials
                        SET tool_cost = (
                            SELECT package_rupees FROM tool_credit_rates
                            WHERE tool_credit_rates.credential_id = it_portal_tool_credentials.id
                            ORDER BY effective_from DESC, id DESC
                            LIMIT 1
                        )
                        WHERE credit_enabled = 1 AND tool_cost IS NULL
                        """
                    )
                )

        # Buffer self-upload tags - see the identical Postgres migration in
        # _ensure_postgres_schema for why this is needed (create_all() only
        # creates tables that don't exist yet, so a pre-existing SQLite dev
        # DB needs this explicit ALTER to pick up the column).
        if _table_exists(conn, "buffer_self_uploads"):
            buffer_self_upload_cols = _table_columns(conn, "buffer_self_uploads")
            if "tags" not in buffer_self_upload_cols:
                conn.execute(text("ALTER TABLE buffer_self_uploads ADD COLUMN tags VARCHAR"))

        # Per-stage configurable approvers - see the identical Postgres
        # migration in _ensure_postgres_schema for why this is needed.
        if _table_exists(conn, "task_stages"):
            task_stage_cols = _table_columns(conn, "task_stages")
            if "approval_mode" not in task_stage_cols:
                conn.execute(text("ALTER TABLE task_stages ADD COLUMN approval_mode VARCHAR(10) NOT NULL DEFAULT 'any'"))
        if _table_exists(conn, "task_stage_assignees"):
            task_stage_assignee_cols = _table_columns(conn, "task_stage_assignees")
            if "approved_at" not in task_stage_assignee_cols:
                conn.execute(text("ALTER TABLE task_stage_assignees ADD COLUMN approved_at TIMESTAMP"))
