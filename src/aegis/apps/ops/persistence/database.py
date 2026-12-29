"""SQLite connection and schema initialization."""

import sqlite3
from contextlib import closing
from pathlib import Path


def get_database_path() -> Path:
    """Respect the existing repository.DB_PATH configuration and test overrides."""
    # Import lazily: repository is the public compatibility facade.
    from .. import repository

    return repository.DB_PATH


def connect() -> sqlite3.Connection:
    """Open a connection; callers own its lifetime and transaction boundary."""
    return sqlite3.connect(get_database_path())


def init_db() -> None:
    path = get_database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS incident (
                incident_id TEXT PRIMARY KEY,
                affected_service TEXT NOT NULL,
                summary TEXT NOT NULL,
                status TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS routed_investigation (
                investigation_id TEXT PRIMARY KEY,

                incident_id TEXT NOT NULL
                    REFERENCES incident(incident_id),

                route_json TEXT NOT NULL,

                status TEXT NOT NULL,

                run_id TEXT,

                confirmed INTEGER
                    CHECK (confirmed IN (0, 1)),

                recovery_plan_id TEXT,

                failure_type TEXT,

                finished_at TEXT
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS
                idx_routed_investigation_incident
            ON routed_investigation (
                incident_id
            )
        """)
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_plan (
                plan_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                affected_service TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL,
                status TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS harness_run (
                run_id TEXT PRIMARY KEY,
                operation TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                error TEXT
            )
        """)
        run_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(harness_run)")
        }
        if "plan_id" not in run_columns:
            conn.execute("ALTER TABLE harness_run ADD COLUMN plan_id TEXT")
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS incident_evidence (
                evidence_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                source TEXT NOT NULL,
                summary TEXT NOT NULL,
                collected_at TEXT NOT NULL
            )
        """)
        
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_plan_event (
                event_id INTEGER PRIMARY KEY,
                plan_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_verification (
                verification_id INTEGER PRIMARY KEY,
                plan_id TEXT NOT NULL,
                affected_service TEXT NOT NULL,
                pending_tasks INTEGER NOT NULL,
                consumption_paused INTEGER NOT NULL,
                outcome TEXT NOT NULL,
                checked_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS backlog_agent_run (
                agent_run_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                plan_id TEXT,
                status TEXT NOT NULL,
                diagnosis_json TEXT,
                tool_calls_json TEXT NOT NULL,
                tool_results_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_agent_run (
                agent_run_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                status TEXT NOT NULL,
                diagnosis_json TEXT,
                verified_diagnosis_json TEXT,
                tool_calls_json TEXT NOT NULL,
                tool_results_json TEXT NOT NULL,
                validated_skill_ids_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_config_agent_run (
                agent_run_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL REFERENCES incident(incident_id),
                status TEXT NOT NULL,
                diagnosis_json TEXT,
                verified_diagnosis_json TEXT,
                tool_calls_json TEXT NOT NULL,
                tool_results_json TEXT NOT NULL,
                validated_skill_ids_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        # 保存 F04 Multi-Agent 完整调查轨迹。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_config_multi_agent_run (
                coordinator_run_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL
                    REFERENCES incident(incident_id),
                trace_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS
                idx_order_config_multi_agent_incident
            ON order_config_multi_agent_run(incident_id)
        """)
        
        # 绑定 F04 恢复计划与经过验证的 Agent 调查记录。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_config_recovery_source (
                plan_id TEXT PRIMARY KEY
                    REFERENCES recovery_plan(plan_id),

                incident_id TEXT NOT NULL
                    REFERENCES incident(incident_id),

                agent_run_id TEXT NOT NULL UNIQUE
                    REFERENCES order_config_agent_run(agent_run_id)
            )
        """)
         # F04 Multi-Agent 恢复计划与原始调查记录的关联表。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS
                order_config_multi_agent_recovery_source (
                    plan_id TEXT NOT NULL PRIMARY KEY
                        REFERENCES recovery_plan(plan_id),

                    incident_id TEXT NOT NULL
                        REFERENCES incident(incident_id),

                    coordinator_run_id TEXT NOT NULL UNIQUE
                        REFERENCES order_config_multi_agent_run(
                            coordinator_run_id
                        )
                )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_recovery_source (
                plan_id TEXT PRIMARY KEY REFERENCES recovery_plan(plan_id),
                incident_id TEXT NOT NULL UNIQUE REFERENCES incident(incident_id),
                agent_run_id TEXT NOT NULL UNIQUE REFERENCES order_agent_run(agent_run_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_recovery_verification (
                verification_id INTEGER PRIMARY KEY,
                plan_id TEXT NOT NULL REFERENCES recovery_plan(plan_id),
                result_json TEXT NOT NULL
            )
        """)
         # 保存 F04 配置回滚后的验证结果。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS order_config_recovery_verification (
                verification_id INTEGER PRIMARY KEY,

                plan_id TEXT NOT NULL
                    REFERENCES recovery_plan(plan_id),

                result_json TEXT NOT NULL
            )
        """)
        # 记录已通过独立验证的 F04 成功恢复案例。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS
                order_config_recovery_case (
                    verification_id INTEGER PRIMARY KEY
                        REFERENCES order_config_recovery_verification(
                            verification_id
                        ),

                    plan_id TEXT NOT NULL UNIQUE
                        REFERENCES recovery_plan(plan_id),

                    execution_run_id TEXT NOT NULL
                        REFERENCES harness_run(run_id)
                )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS backlog_agent_checkpoint (
                agent_run_id TEXT PRIMARY KEY,
                incident_id TEXT NOT NULL,
                remaining_model_turns INTEGER NOT NULL,
                remaining_tool_calls INTEGER NOT NULL,
                tool_calls_json TEXT NOT NULL,
                tool_results_json TEXT NOT NULL
            )
        """)
        for table in ("backlog_agent_run", "backlog_agent_checkpoint"):
            columns = {
                row[1] for row in conn.execute(f"PRAGMA table_info({table})")
            }
            if "metrics_backend" not in columns:
                conn.execute(
                    f"""
                    ALTER TABLE {table}
                    ADD COLUMN metrics_backend TEXT NOT NULL DEFAULT 'direct'
                    CHECK (metrics_backend IN ('direct', 'mcp'))
                    """
                )
            if "historical_cases_json" not in columns:
                conn.execute(
                    f"""
                    ALTER TABLE {table}
                    ADD COLUMN historical_cases_json TEXT
                    """
                )
                
        agent_run_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(backlog_agent_run)")
        }
        if "validated_skill_ids_json" not in agent_run_columns:
            conn.execute(
                "ALTER TABLE backlog_agent_run "
                "ADD COLUMN validated_skill_ids_json TEXT"
            )

        conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_processing_baseline (
                plan_id TEXT PRIMARY KEY NOT NULL,
                sampled_at TEXT NOT NULL,
                completed_tasks INTEGER NOT NULL CHECK (completed_tasks >= 0),
                total_processing_seconds REAL NOT NULL CHECK (total_processing_seconds >= 0),
                histogram_created_at REAL
            )
        """)
        baseline_columns = {
            row[1]
            for row in conn.execute("PRAGMA table_info(recovery_processing_baseline)")
        }
        if "histogram_created_at" not in baseline_columns:
            conn.execute(
                "ALTER TABLE recovery_processing_baseline "
                "ADD COLUMN histogram_created_at REAL"
            )
            
        # 创建 Memory 数据表
        conn.execute("""
            CREATE TABLE IF NOT EXISTS recovery_case (
                verification_id INTEGER PRIMARY KEY
                    REFERENCES recovery_verification(verification_id),

                agent_run_id TEXT NOT NULL
                    REFERENCES backlog_agent_run(agent_run_id),

                execution_run_id TEXT NOT NULL
                    REFERENCES harness_run(run_id)
            )
        """)
