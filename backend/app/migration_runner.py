from __future__ import annotations

import argparse
import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

_MIGRATION_FILE = re.compile(
    r"^(?P<version>\d{4})_(?P<name>[a-z0-9_]+)\.(?P<direction>up|down)\.sql$"
)
_MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


@dataclass(frozen=True)
class Migration:
    version: str
    name: str
    up_path: Path
    down_path: Path

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.up_path.read_bytes()).hexdigest()

    @property
    def down_checksum(self) -> str:
        return hashlib.sha256(self.down_path.read_bytes()).hexdigest()


def load_migrations() -> list[Migration]:
    pairs: dict[tuple[str, str], dict[str, Path]] = {}
    for path in _MIGRATIONS_DIR.glob("*.sql"):
        match = _MIGRATION_FILE.fullmatch(path.name)
        if match is None:
            raise RuntimeError(f"Unrecognized migration filename: {path.name}")
        key = (match["version"], match["name"])
        pairs.setdefault(key, {})[match["direction"]] = path
    migrations: list[Migration] = []
    for (version, name), paths in sorted(pairs.items()):
        if set(paths) != {"up", "down"}:
            raise RuntimeError(f"Migration {version}_{name} must have up and down SQL")
        migrations.append(Migration(version, name, paths["up"], paths["down"]))
    return migrations


def run(direction: str) -> None:
    if direction not in {"up", "down"}:
        raise ValueError("Migration direction must be 'up' or 'down'")
    dsn = os.getenv("MIGRATIONS_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "Set MIGRATIONS_DATABASE_URL or DATABASE_URL before migrating"
        )
    migrations = load_migrations()
    if not migrations:
        raise RuntimeError("No versioned SQL migrations were found")

    with psycopg.connect(dsn, connect_timeout=10) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS public.droplink_migration_history (
                version text PRIMARY KEY,
                checksum text NOT NULL,
                down_checksum text,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
            """
        )
        connection.execute(
            """
            ALTER TABLE public.droplink_migration_history
            ADD COLUMN IF NOT EXISTS down_checksum text
            """
        )
        with connection.transaction():
            connection.execute(
                "SELECT pg_advisory_xact_lock(hashtext('droplink:sql-migrations'))"
            )
            applied = {
                row[0]: (row[1], row[2])
                for row in connection.execute(
                    """
                    SELECT version, checksum, down_checksum
                    FROM public.droplink_migration_history
                    ORDER BY version
                    """
                ).fetchall()
            }
            if direction == "up":
                for migration in migrations:
                    old_checksums = applied.get(migration.version)
                    if old_checksums is not None:
                        if old_checksums[0] != migration.checksum:
                            raise RuntimeError(
                                f"Applied migration {migration.version} has changed"
                            )
                        if old_checksums[1] is None:
                            # Backfill older history rows after the current rollback
                            # script has been reviewed and before allowing rollback.
                            connection.execute(
                                """
                                UPDATE public.droplink_migration_history
                                SET down_checksum = %s WHERE version = %s
                                """,
                                (migration.down_checksum, migration.version),
                            )
                        elif old_checksums[1] != migration.down_checksum:
                            raise RuntimeError(
                                f"Rollback migration {migration.version} has changed"
                            )
                        continue
                    connection.execute(migration.up_path.read_text(encoding="utf-8"))
                    connection.execute(
                        """
                        INSERT INTO public.droplink_migration_history
                            (version, checksum, down_checksum)
                        VALUES (%s, %s, %s)
                        """,
                        (
                            migration.version,
                            migration.checksum,
                            migration.down_checksum,
                        ),
                    )
                    print(f"Applied migration {migration.version}_{migration.name}")
            else:
                latest = next(
                    (
                        migration
                        for migration in reversed(migrations)
                        if migration.version in applied
                    ),
                    None,
                )
                if latest is None:
                    print("No migrations to roll back")
                    return
                applied_checksum, applied_down_checksum = applied[latest.version]
                if applied_checksum != latest.checksum:
                    raise RuntimeError(
                        f"Applied migration {latest.version} has changed"
                    )
                if applied_down_checksum != latest.down_checksum:
                    raise RuntimeError(
                        f"Rollback migration {latest.version} has changed or is "
                        "missing its recorded checksum; run migrations up first"
                    )
                connection.execute(latest.down_path.read_text(encoding="utf-8"))
                connection.execute(
                    "DELETE FROM public.droplink_migration_history WHERE version = %s",
                    (latest.version,),
                )
                print(f"Rolled back migration {latest.version}_{latest.name}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Apply or roll back DropLink SQL migrations"
    )
    parser.add_argument("direction", choices=("up", "down"))
    args = parser.parse_args()
    run(args.direction)


if __name__ == "__main__":
    main()
