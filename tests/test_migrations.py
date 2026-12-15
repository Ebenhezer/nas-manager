from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from sqlalchemy import inspect

from app.core.config import Settings
from app.db.migrations import (
    alembic_config,
    get_current_revision,
    get_head_revision,
    upgrade_to_head,
)
from app.db.session import Database


def test_upgrade_creates_schema_and_reaches_head(settings: Settings) -> None:
    settings.ensure_directories()
    db = Database(settings.resolved_database_url)
    try:
        assert get_current_revision(db.engine) is None
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
        tables = set(inspect(db.engine).get_table_names())
        assert {
            "app_settings",
            "alembic_version",
            "users",
            "groups",
            "roles",
            "role_permissions",
            "auth_sessions",
            "audit_events",
            "user_groups",
            "user_roles",
            "group_roles",
            "samba_shares",
            "public_upload_quotas",
            "public_upload_files",
            "api_tokens",
            "upload_sessions",
            "file_changes",
            *PHASE10_TABLES,
            *PHASE11_TABLES,
            "config_import_runs",
        } <= tables
    finally:
        db.dispose()


def test_upgrade_is_idempotent(settings: Settings) -> None:
    settings.ensure_directories()
    upgrade_to_head(settings)
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert get_current_revision(db.engine) == get_head_revision(settings)
    finally:
        db.dispose()


def test_downgrade_removes_schema(settings: Settings) -> None:
    settings.ensure_directories()
    upgrade_to_head(settings)
    command.downgrade(alembic_config(settings), "base")
    db = Database(settings.resolved_database_url)
    try:
        assert "app_settings" not in inspect(db.engine).get_table_names()
        assert get_current_revision(db.engine) is None
    finally:
        db.dispose()


def test_single_migration_head(settings: Settings) -> None:
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(alembic_config(settings))
    assert len(script.get_heads()) == 1


def test_models_match_migrations(migrated_settings: Settings) -> None:
    """Autogenerate must find no drift between ORM models and migrations."""
    from alembic.autogenerate import compare_metadata
    from alembic.runtime.migration import MigrationContext

    import app.models  # noqa: F401
    from app.db.base import Base

    db = Database(migrated_settings.resolved_database_url)
    try:
        with db.engine.connect() as connection:
            context = MigrationContext.configure(connection)
            assert compare_metadata(context, Base.metadata) == []
    finally:
        db.dispose()


def test_current_revision_reports_diverged_rows(migrated_settings: Settings) -> None:
    from sqlalchemy import text

    db = Database(migrated_settings.resolved_database_url)
    try:
        with db.engine.begin() as connection:
            connection.execute(text("INSERT INTO alembic_version (version_num) VALUES ('zzz')"))
        current = get_current_revision(db.engine)
        assert current == "0022,zzz"
        assert current != get_head_revision(migrated_settings)
    finally:
        db.dispose()


def test_alembic_cli_runs_from_project_root_and_creates_state_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the console script must import `app` and work before the app ever started."""
    import subprocess
    import sys

    from app.db.migrations import PROJECT_ROOT

    state_dir = tmp_path / "fresh" / "state"  # does not exist yet
    env = {k: v for k, v in os.environ.items() if not k.startswith("NAS_")} | {
        "NAS_DATA_DIR": str(state_dir)
    }
    alembic_bin = Path(sys.executable).parent / "alembic"
    result = subprocess.run(  # noqa: S603
        [str(alembic_bin), "upgrade", "head"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (state_dir / "nas.db").is_file()
    current = subprocess.run(  # noqa: S603
        [str(alembic_bin), "current"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert "0022" in current.stdout + current.stderr


def test_phase7_downgrade_and_reupgrade(settings: Settings) -> None:
    """0007 drops the remote-sync tables and grants on downgrade and re-applies cleanly."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    tables = {"remote_connections", "sync_jobs", "sync_job_entries", "sync_runs", "sync_conflicts"}
    grants_sql = text(
        "SELECT r.name, p.permission FROM role_permissions p JOIN roles r ON r.id = p.role_id"
        " WHERE p.permission LIKE 'remotes:%' ORDER BY 1, 2"
    )
    db = Database(settings.resolved_database_url)
    try:
        assert tables <= set(inspect(db.engine).get_table_names())
        with db.engine.connect() as connection:
            assert connection.execute(grants_sql).all() == [
                ("admin", "remotes:read"),
                ("admin", "remotes:write"),
                ("operator", "remotes:read"),
            ]
        command.downgrade(alembic_config(settings), "0006")
        assert not tables & set(inspect(db.engine).get_table_names())
        with db.engine.connect() as connection:
            assert connection.execute(grants_sql).all() == []
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
    finally:
        db.dispose()


def test_phase8_downgrade_and_reupgrade(settings: Settings) -> None:
    """0008 drops the media tables and every media:* grant, and re-applies cleanly."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    tables = {
        "media_libraries",
        "media_library_groups",
        "media_items",
        "media_albums",
        "media_album_items",
        "media_changes",
    }
    grants_sql = text(
        "SELECT r.name, p.permission FROM role_permissions p JOIN roles r ON r.id = p.role_id"
        " WHERE p.permission LIKE 'media:%' ORDER BY 1, 2"
    )
    db = Database(settings.resolved_database_url)
    try:
        assert tables <= set(inspect(db.engine).get_table_names())
        with db.engine.connect() as connection:
            assert connection.execute(grants_sql).all() == [
                ("admin", "media:admin"),
                ("admin", "media:read"),
                ("admin", "media:write"),
                ("operator", "media:read"),
                ("operator", "media:write"),
                ("viewer", "media:read"),
                ("viewer", "media:write"),
            ]
        command.downgrade(alembic_config(settings), "0007")
        assert not tables & set(inspect(db.engine).get_table_names())
        with db.engine.connect() as connection:
            assert connection.execute(grants_sql).all() == []
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
    finally:
        db.dispose()


def test_phase9_downgrade_and_reupgrade(settings: Settings) -> None:
    """0009 drops media_transcodes and the playback/rotation columns, and re-applies."""
    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert "media_transcodes" in inspect(db.engine).get_table_names()
        columns = {c["name"] for c in inspect(db.engine).get_columns("media_items")}
        assert {"playback", "rotation"} <= columns
        command.downgrade(alembic_config(settings), "0008")
        assert "media_transcodes" not in inspect(db.engine).get_table_names()
        columns = {c["name"] for c in inspect(db.engine).get_columns("media_items")}
        assert not {"playback", "rotation"} & columns
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
    finally:
        db.dispose()


PHASE10_TABLES = {
    "metric_samples",
    "monitor_checks",
    "alert_rules",
    "alerts",
    "alert_channels",
    "alert_notifications",
}


def test_phase10_downgrade_and_reupgrade(settings: Settings) -> None:
    """0010 seeds the built-in rules, drops its six tables, and re-applies."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert set(inspect(db.engine).get_table_names()) >= PHASE10_TABLES
        with db.engine.connect() as connection:
            rules = connection.execute(
                text("SELECT name, metric, builtin, enabled FROM alert_rules")
            ).all()
        assert len(rules) == 10
        assert all(row.builtin and row.enabled for row in rules)
        assert {row.metric for row in rules} >= {"disk_percent", "raid_degraded", "service_down"}
        command.downgrade(alembic_config(settings), "0009")
        assert not PHASE10_TABLES & set(inspect(db.engine).get_table_names())
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
        with db.engine.connect() as connection:
            count = connection.execute(text("SELECT COUNT(*) FROM alert_rules")).scalar_one()
        assert count == 10
    finally:
        db.dispose()


PHASE11_TABLES = {
    "backup_repositories",
    "backup_jobs",
    "backup_runs",
    "backup_snapshots",
    "backup_blobs",
}


def test_phase11_downgrade_and_reupgrade(settings: Settings) -> None:
    """0011 grants the backup permissions, drops its five tables, and re-applies."""
    from sqlalchemy import text

    def grants(db: Database) -> set[tuple[str, str]]:
        with db.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT r.name, p.permission FROM role_permissions p "
                    "JOIN roles r ON r.id = p.role_id WHERE p.permission LIKE 'backup:%'"
                )
            ).all()
        return {(row[0], row[1]) for row in rows}

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert set(inspect(db.engine).get_table_names()) >= PHASE11_TABLES
        assert grants(db) == {
            ("admin", "backup:read"),
            ("admin", "backup:write"),
            ("admin", "backup:restore"),
            ("operator", "backup:read"),
        }
        command.downgrade(alembic_config(settings), "0010")
        assert not PHASE11_TABLES & set(inspect(db.engine).get_table_names())
        assert grants(db) == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == get_head_revision(settings)
        assert len(grants(db)) == 4
    finally:
        db.dispose()


def test_phase12_downgrade_and_reupgrade(settings: Settings) -> None:
    """0012 adds the import history table and the admin-only config permissions."""
    from sqlalchemy import text

    def grants(db: Database) -> set[tuple[str, str]]:
        with db.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT r.name, p.permission FROM role_permissions p "
                    "JOIN roles r ON r.id = p.role_id WHERE p.permission LIKE 'config:%'"
                )
            ).all()
        return {(row[0], row[1]) for row in rows}

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert "config_import_runs" in inspect(db.engine).get_table_names()
        assert grants(db) == {("admin", "config:export"), ("admin", "config:import")}
        command.downgrade(alembic_config(settings), "0011")
        assert "config_import_runs" not in inspect(db.engine).get_table_names()
        assert grants(db) == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert len(grants(db)) == 2
    finally:
        db.dispose()


def test_phase13_downgrade_and_reupgrade(settings: Settings) -> None:
    """0013 adds syslog destinations and the audit chain column; existing
    audit events survive the round trip."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        inspector = inspect(db.engine)
        assert "syslog_destinations" in inspector.get_table_names()
        columns = {column["name"] for column in inspector.get_columns("audit_events")}
        assert "chain_hash" in columns
        with db.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO audit_events (event, category, outcome, actor_username) "
                    "VALUES ('user.created', 'user', 'success', 'admin')"
                )
            )
        command.downgrade(alembic_config(settings), "0012")
        inspector = inspect(db.engine)
        assert "syslog_destinations" not in inspector.get_table_names()
        assert "chain_hash" not in {c["name"] for c in inspector.get_columns("audit_events")}
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        with db.engine.connect() as connection:
            count = connection.execute(text("SELECT count(*) FROM audit_events")).scalar_one()
        assert count == 1
    finally:
        db.dispose()


def test_phase14_downgrade_and_reupgrade(settings: Settings) -> None:
    """0014 adds the per-user media favorites table."""
    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert "media_favorites" in inspect(db.engine).get_table_names()
        command.downgrade(alembic_config(settings), "0013")
        assert "media_favorites" not in inspect(db.engine).get_table_names()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
    finally:
        db.dispose()


def test_phase16_downgrade_and_reupgrade(settings: Settings) -> None:
    """0015 adds file transfers and grants removable:* to admin and operator."""
    from sqlalchemy import text

    def grants(db: Database) -> set[tuple[str, str]]:
        with db.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT r.name, p.permission FROM role_permissions p "
                    "JOIN roles r ON r.id = p.role_id WHERE p.permission LIKE 'removable:%'"
                )
            ).all()
        return {(row[0], row[1]) for row in rows}

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert "file_transfers" in inspect(db.engine).get_table_names()
        assert grants(db) == {
            ("admin", "removable:read"),
            ("admin", "removable:write"),
            ("operator", "removable:read"),
            ("operator", "removable:write"),
        }
        command.downgrade(alembic_config(settings), "0014")
        assert "file_transfers" not in inspect(db.engine).get_table_names()
        assert grants(db) == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
    finally:
        db.dispose()


def test_phase17_downgrade_and_reupgrade(settings: Settings) -> None:
    """0016 grants public_share:* to admin and public_share:read to operator."""
    from sqlalchemy import text

    def grants(db: Database) -> set[tuple[str, str]]:
        with db.engine.connect() as connection:
            rows = connection.execute(
                text(
                    "SELECT r.name, p.permission FROM role_permissions p "
                    "JOIN roles r ON r.id = p.role_id WHERE p.permission LIKE 'public_share:%'"
                )
            ).all()
        return {(row[0], row[1]) for row in rows}

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        assert grants(db) == {
            ("admin", "public_share:read"),
            ("admin", "public_share:write"),
            ("admin", "public_share:protect"),  # 0018
            ("operator", "public_share:read"),
        }
        command.downgrade(alembic_config(settings), "0015")
        assert grants(db) == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert len(grants(db)) == 4
    finally:
        db.dispose()


def test_phase18_downgrade_and_reupgrade(settings: Settings) -> None:
    """0017 adds where each public upload was stored; rows survive the trip."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)
    try:
        columns = {c["name"] for c in inspect(db.engine).get_columns("public_upload_files")}
        assert {"location", "stored_path"} <= columns
        with db.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO public_upload_files (uploader_key, filename, size_bytes) "
                    "VALUES ('ip:1.2.3.4', 'a.txt', 1)"
                )
            )
        command.downgrade(alembic_config(settings), "0016")
        columns = {c["name"] for c in inspect(db.engine).get_columns("public_upload_files")}
        assert "location" not in columns
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        with db.engine.connect() as connection:
            row = connection.execute(
                text("SELECT location, stored_path FROM public_upload_files")
            ).one()
        assert tuple(row) == (None, None)
    finally:
        db.dispose()


def test_phase19_downgrade_and_reupgrade(settings: Settings) -> None:
    """0018 adds the protected-folder tables and grants public_share:protect to admin."""
    from sqlalchemy import inspect, text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)

    def protect_grants() -> set[str]:
        with db.engine.connect() as connection:
            return {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT r.name FROM role_permissions p JOIN roles r ON r.id = p.role_id "
                        "WHERE p.permission = 'public_share:protect'"
                    )
                )
            }

    try:
        tables = set(inspect(db.engine).get_table_names())
        assert {"protected_folders", "protected_folder_grants"} <= tables
        assert protect_grants() == {"admin"}
        command.downgrade(alembic_config(settings), "0017")
        tables = set(inspect(db.engine).get_table_names())
        assert "protected_folders" not in tables
        assert "protected_folder_grants" not in tables
        assert protect_grants() == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert protect_grants() == {"admin"}
    finally:
        db.dispose()


def test_phase20_downgrade_and_reupgrade(settings: Settings) -> None:
    """0019 adds the USB destination columns to sync_jobs; a downgrade drops
    USB jobs (they cannot be expressed without them) and keeps NAS jobs."""
    from sqlalchemy import inspect, text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)

    def columns() -> set[str]:
        return {column["name"] for column in inspect(db.engine).get_columns("sync_jobs")}

    try:
        assert {"local_kind", "local_drive_id", "local_drive_label"} <= columns()
        with db.engine.begin() as connection:
            connection.execute(
                text(
                    "INSERT INTO remote_connections (id, name, provider, config) "
                    "VALUES (1, 'r', 'sftp', '{}')"
                )
            )
            for job_id, kind in ((1, "nas"), (2, "usb")):
                connection.execute(
                    text(
                        "INSERT INTO sync_jobs (id, name, connection_id, local_kind, local_root, "
                        "direction) VALUES (:id, :name, 1, :kind, '/srv', 'pull')"
                    ),
                    {"id": job_id, "name": f"job{job_id}", "kind": kind},
                )
            connection.execute(
                text(
                    "INSERT INTO sync_runs (job_id, status, trigger) "
                    "VALUES (2, 'succeeded', 'manual')"
                )
            )
        command.downgrade(alembic_config(settings), "0018")
        assert "local_kind" not in columns()
        with db.engine.connect() as connection:
            assert connection.execute(text("SELECT id FROM sync_jobs")).scalars().all() == [1]
            assert connection.execute(text("SELECT count(*) FROM sync_runs")).scalar() == 0
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        with db.engine.connect() as connection:
            kinds = connection.execute(text("SELECT local_kind FROM sync_jobs")).scalars().all()
        assert kinds == ["nas"]
    finally:
        db.dispose()


def test_disks_format_permission_downgrade_and_reupgrade(settings: Settings) -> None:
    """0020 grants disks:format to admin only (operators never erase drives)."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)

    def format_grants() -> set[str]:
        with db.engine.connect() as connection:
            return {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT r.name FROM role_permissions p JOIN roles r ON r.id = p.role_id "
                        "WHERE p.permission = 'disks:format'"
                    )
                )
            }

    try:
        assert format_grants() == {"admin"}
        command.downgrade(alembic_config(settings), "0019")
        assert format_grants() == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert format_grants() == {"admin"}
    finally:
        db.dispose()


def test_folder_access_tables_downgrade_and_reupgrade(settings: Settings) -> None:
    """0021 adds the private-folder tables and grants files:admin to admin only."""
    from sqlalchemy import inspect, text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)

    def admin_grants() -> set[str]:
        with db.engine.connect() as connection:
            return {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT r.name FROM role_permissions p JOIN roles r ON r.id = p.role_id "
                        "WHERE p.permission = 'files:admin'"
                    )
                )
            }

    def tables() -> set[str]:
        return set(inspect(db.engine).get_table_names())

    try:
        assert admin_grants() == {"admin"}
        assert {"folder_rules", "folder_rule_grants"} <= tables()
        command.downgrade(alembic_config(settings), "0020")
        db.engine.dispose()
        assert admin_grants() == set()
        assert not {"folder_rules", "folder_rule_grants"} & tables()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert admin_grants() == {"admin"}
    finally:
        db.dispose()


def test_shared_folders_permission_downgrade_and_reupgrade(settings: Settings) -> None:
    """0022 grants files:shared to every seeded role."""
    from sqlalchemy import text

    settings.ensure_directories()
    upgrade_to_head(settings)
    db = Database(settings.resolved_database_url)

    def holders() -> set[str]:
        with db.engine.connect() as connection:
            return {
                row[0]
                for row in connection.execute(
                    text(
                        "SELECT r.name FROM role_permissions p JOIN roles r ON r.id = p.role_id "
                        "WHERE p.permission = 'files:shared'"
                    )
                )
            }

    try:
        assert holders() == {"admin", "operator", "viewer"}
        command.downgrade(alembic_config(settings), "0021")
        db.engine.dispose()
        assert holders() == set()
        upgrade_to_head(settings)
        assert get_current_revision(db.engine) == "0022"
        assert holders() == {"admin", "operator", "viewer"}
    finally:
        db.dispose()
