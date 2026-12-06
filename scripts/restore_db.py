import re
import json
import gzip
import shutil
import argparse
import tempfile
import subprocess
import secrets
import uuid
import hashlib

from pathlib import Path

from backup_db import (
    DB_NAME,
    DB_HOST,
    BACKUP_BUCKET,
    aws_command,
    get_database_credentials,
    create_mysql_config,
    calculate_checksum,
    run_command,
    get_data_fingerprints
)


# ==========================================================
# 1. CONFIGURATION
# ==========================================================

TEST_DB_NAME = "MediSlotDB_restore_test"


# ==========================================================
# 2. EXECUTE MYSQL QUERIES
# ==========================================================

def mysql_query(config_path, query, database=None):

    command = [
        "mysql",
        f"--defaults-extra-file={config_path}",
        "--batch",
        "--skip-column-names"
    ]

    if database:
        command.extend(["--database", database])

    command.extend(["--execute", "SET SESSION information_schema_stats_expiry=0; " + query])

    return run_command(command)


# ==========================================================
# 3. VALIDATE BACKUP ID
# ==========================================================

def get_backup_prefix(backup_id):

    if not re.fullmatch(
        r"\d{8}T\d{6}Z-[a-f0-9]{12}",
        backup_id
    ):
        raise RuntimeError("Invalid backup ID.")

    backup_date = (
        f"{backup_id[0:4]}-"
        f"{backup_id[4:6]}-"
        f"{backup_id[6:8]}"
    )

    return f"backups/{backup_date}/{backup_id}"


# ==========================================================
# 4. DOWNLOAD BACKUP FILES FROM S3
# ==========================================================

def download_backup(directory, backup_prefix):

    required_files = [
        "_SUCCESS",
        "metadata.json",
        "row_counts.json",
        "checksum.sha256",
        f"{DB_NAME}.sql.gz"
    ]

    for filename in required_files:

        source = (
            f"s3://{BACKUP_BUCKET}/"
            f"{backup_prefix}/{filename}"
        )

        destination = directory / filename

        aws_command(
            "s3", "cp",
            source,
            str(destination),
            "--only-show-errors"
        )

        print(f"Downloaded: {filename}")

    metadata = json.loads((directory / "metadata.json").read_text())
    version = metadata.get("backup_format_version", 1)
    if version not in (1, 2):
        raise RuntimeError("Unsupported backup format.")
    if version == 2:
        for filename in ("data_fingerprints.json", "schema_metadata.json"):
            aws_command("s3", "cp", f"s3://{BACKUP_BUCKET}/{backup_prefix}/{filename}",
                        str(directory / filename), "--only-show-errors")
            print(f"Downloaded: {filename}")



# ==========================================================
# 5. VERIFY BACKUP INTEGRITY
# ==========================================================

def verify_backup(directory, backup_id, backup_prefix):

    metadata = json.loads(
        (directory / "metadata.json").read_text(
            encoding="utf-8"
        )
    )

    row_counts = json.loads(
        (directory / "row_counts.json").read_text(
            encoding="utf-8"
        )
    )

    success_marker = (
        directory / "_SUCCESS"
    ).read_text(encoding="utf-8").strip()

    if success_marker != backup_id:
        raise RuntimeError("Invalid backup success marker.")

    if metadata["backup_id"] != backup_id:
        raise RuntimeError("Backup ID mismatch.")

    if metadata["database"] != DB_NAME:
        raise RuntimeError("Database name mismatch.")

    if metadata["database_host"] != DB_HOST:
        raise RuntimeError("Database host mismatch.")

    if metadata["s3_bucket"] != BACKUP_BUCKET:
        raise RuntimeError("Backup bucket mismatch.")

    if metadata["s3_prefix"].rstrip("/") != backup_prefix:
        raise RuntimeError("Backup prefix mismatch.")

    if not metadata["row_counts_before_after_match"]:
        raise RuntimeError("Source row counts changed.")

    if not row_counts:
        raise RuntimeError("Backup table inventory is empty.")

    if any(
        type(count) is not int or count < 0
        for count in row_counts.values()
    ):
        raise RuntimeError("Invalid row count metadata.")

    if sorted(metadata["tables"]) != sorted(row_counts):
        raise RuntimeError("Table inventory mismatch.")

    if metadata["table_count"] != len(row_counts):
        raise RuntimeError("Table count mismatch.")

    if metadata["total_rows"] != sum(row_counts.values()):
        raise RuntimeError("Total row count mismatch.")

    checksum_parts = (
        directory / "checksum.sha256"
    ).read_text(encoding="utf-8").strip().split()

    if len(checksum_parts) != 2:
        raise RuntimeError("Invalid checksum file.")

    expected_checksum, filename = checksum_parts

    if filename != f"{DB_NAME}.sql.gz":
        raise RuntimeError("Unexpected backup filename.")

    gzip_path = directory / filename

    actual_checksum = calculate_checksum(gzip_path)

    if actual_checksum != expected_checksum:
        raise RuntimeError("Backup checksum mismatch.")

    if actual_checksum != metadata["sha256"]:
        raise RuntimeError("Metadata checksum mismatch.")

    if gzip_path.stat().st_size != metadata["compressed_size_bytes"]:
        raise RuntimeError("Compressed file size mismatch.")

    print("Backup metadata verified successfully.")
    print("SHA-256 checksum verified successfully.")

    return metadata, row_counts


# ==========================================================
# 6. DECOMPRESS BACKUP
# ==========================================================

def decompress_backup(directory, metadata):

    gzip_path = directory / f"{DB_NAME}.sql.gz"
    sql_path = directory / f"{DB_NAME}.sql"

    with gzip.open(gzip_path, "rb") as source:

        with open(sql_path, "wb") as destination:

            shutil.copyfileobj(source, destination)

    if sql_path.stat().st_size == 0:
        raise RuntimeError("SQL backup is empty.")

    if sql_path.stat().st_size != metadata["sql_size_bytes"]:
        raise RuntimeError("SQL file size mismatch.")

    print("SQL backup decompressed successfully.")

    return sql_path


# ==========================================================
# 7. CREATE TEST DATABASE
# ==========================================================

def create_test_database(config_path, schema=None):

    # Safety protection: never restore into the original DB.
    if TEST_DB_NAME.lower() == DB_NAME.lower():
        raise RuntimeError(
            "Restoration into the original database is prohibited."
        )

    existing_database = mysql_query(
        config_path,
        f"""
        SELECT SCHEMA_NAME
        FROM information_schema.SCHEMATA
        WHERE SCHEMA_NAME = '{TEST_DB_NAME}';
        """
    )

    if existing_database:
        raise RuntimeError(
            "Test database already exists. "
            "Inspect it before attempting another restoration."
        )

    # Preserve the original database charset and collation.
    settings = mysql_query(
        config_path,
        f"""
        SELECT DEFAULT_CHARACTER_SET_NAME,
               DEFAULT_COLLATION_NAME
        FROM information_schema.SCHEMATA
        WHERE SCHEMA_NAME = '{DB_NAME}';
        """
    ).split("\t")

    if len(settings) != 2:
        raise RuntimeError("Unable to retrieve database settings.")

    if schema is not None:
        settings = [schema["character_set"], schema["collation"]]
    charset, collation = settings

    if not all(
        re.fullmatch(r"[A-Za-z0-9_]+", value)
        for value in settings
    ):
        raise RuntimeError("Invalid database settings.")

    mysql_query(
        config_path,
        f"""
        CREATE DATABASE `{TEST_DB_NAME}`
        CHARACTER SET {charset}
        COLLATE {collation};
        """
    )

    print(f"Test database created: {TEST_DB_NAME}")


# ==========================================================
# 8. RESTORE SQL BACKUP
# ==========================================================

def drop_restore_user(config_path, username):
    if not re.fullmatch(r"ms_restore_[a-f0-9]{12}", username):
        raise RuntimeError("Invalid temporary username.")
    mysql_query(config_path, f"DROP USER IF EXISTS '{username}'@'%';")
    print("Temporary restoration user removed.")


def create_restore_user(config_path, target=TEST_DB_NAME):
    if target not in (DB_NAME, TEST_DB_NAME):
        raise RuntimeError("Unsafe restoration target.")

    username = "ms_restore_" + uuid.uuid4().hex[:12]
    password = secrets.token_hex(32)
    account = f"'{username}'@'%'"
    # Escape underscores: MySQL database-level grants treat them as wildcards.
    partial_revokes = mysql_query(config_path, "SELECT @@GLOBAL.partial_revokes;")
    if partial_revokes not in ("0", "1"):
        raise RuntimeError("Unexpected MySQL partial_revokes setting.")
    grant_schema = (target if partial_revokes == "1"
                    else target.replace("_", r"\_"))
    query = (
        f"CREATE USER {account} IDENTIFIED BY '{password}' REQUIRE SSL;"
        f"GRANT SELECT, INSERT, CREATE, ALTER, INDEX, REFERENCES, LOCK TABLES "
        f"ON `{grant_schema}`.* TO {account};"
    )
    try:
        subprocess.run(
            ["mysql", f"--defaults-extra-file={config_path}", "--batch"],
            input=query, text=True, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True
        )
    except Exception:
        drop_restore_user(config_path, username)
        raise RuntimeError("Unable to create restricted restoration user.") from None
    print(f"Temporary restricted restoration user created for: {target}")
    return {"username": username, "password": password}


def verify_restore_permissions(config_path, target=TEST_DB_NAME):
    if target not in (DB_NAME, TEST_DB_NAME):
        raise RuntimeError("Unsafe restoration target.")
    if mysql_query(config_path, "SELECT DATABASE();", target) != target:
        raise RuntimeError("Unable to confirm target database access.")
    result = subprocess.run(
        ["mysql", f"--defaults-extra-file={config_path}",
         "--database", (DB_NAME if target == TEST_DB_NAME else TEST_DB_NAME), "--execute", "SELECT 1;"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    if result.returncode == 0 or "ERROR 1044" not in result.stderr:
        raise RuntimeError("Unable to confirm other database access denial.")
    print("Target database access: ALLOWED")
    print("Other database access: DENIED")


def restore_database(config_path, sql_path, target=TEST_DB_NAME):

    if target not in (DB_NAME, TEST_DB_NAME):
        raise RuntimeError("Unsafe restoration target.")

    command = [
        "mysql",
        f"--defaults-extra-file={config_path}",
        "--binary-mode",
        "--local-infile=0",
        "--database", target
    ]

    with open(sql_path, "rb") as sql_file:

        result = subprocess.run(
            command,
            stdin=sql_file,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False
        )
        if result.returncode != 0:
            # Report only numeric MySQL error codes and SQL line numbers.
            details = re.findall(rb"ERROR (\d+)(?: \([A-Z0-9]+\))?(?: at line (\d+))?", result.stderr)
            for code, line in details:
                print(f"MySQL import error code: {code.decode()}, SQL line: {line.decode() or 'unknown'}", flush=True)
            raise RuntimeError("SQL import failed; inspect target before retrying.")

    print("SQL restoration completed successfully.")


# ==========================================================
# 9. GET RESTORED TABLES
# ==========================================================

def get_restored_tables(config_path, target=TEST_DB_NAME):

    result = mysql_query(
        config_path,
        """
        SELECT TABLE_NAME
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME;
        """,
        target
    )

    return result.splitlines() if result else []


# ==========================================================
# 10. VALIDATE RESTORED RECORDS
# ==========================================================

def validate_restored_data(config_path, expected_counts, target=TEST_DB_NAME):

    restored_tables = get_restored_tables(config_path, target)

    if sorted(restored_tables) != sorted(expected_counts):
        print(f"Expected tables: {len(expected_counts)}")
        print(f"Restored tables: {len(restored_tables)}")
        missing_tables = sorted(set(expected_counts) - set(restored_tables))
        unexpected_tables = sorted(set(restored_tables) - set(expected_counts))
        print(f"Missing tables: {missing_tables}")
        print(f"Unexpected tables: {unexpected_tables}")
        raise RuntimeError("Restored table inventory mismatch.")

    restored_counts = {}

    print("\nRESTORED TABLE VALIDATION")
    print("-" * 70)

    for table, expected_count in sorted(
        expected_counts.items()
    ):

        safe_table = table.replace("`", "``")

        actual_count = int(
            mysql_query(
                config_path,
                f"SELECT COUNT(*) FROM `{safe_table}`;",
                target
            )
        )

        restored_counts[table] = actual_count

        status = (
            "PASS"
            if actual_count == expected_count
            else "FAIL"
        )

        print(
            f"{table}: "
            f"Expected={expected_count}, "
            f"Restored={actual_count}, "
            f"Status={status}"
        )

    if restored_counts != expected_counts:
        raise RuntimeError("Restored row counts do not match.")

    print("-" * 70)
    print("All restored table row counts match.")

    return restored_counts


# ==========================================================
# 11. MAIN RESTORATION WORKFLOW
# ==========================================================

def load_validation(directory, metadata, counts):
    if metadata.get("backup_format_version", 1) == 1:
        return None, None
    if not all(metadata.get(k) is True for k in (
        "data_fingerprints_before_after_match", "schema_before_after_match")):
        raise RuntimeError("Source validation flags missing.")
    for name in ("row_counts.json", "data_fingerprints.json", "schema_metadata.json"):
        if calculate_checksum(directory / name) != metadata["validation_file_sha256"][name]:
            raise RuntimeError("Validation file checksum mismatch.")
    fingerprints = json.loads((directory / "data_fingerprints.json").read_text())
    schema = json.loads((directory / "schema_metadata.json").read_text())
    if fingerprints["algorithm"] != "sha256-mysqldump-v1":
        raise RuntimeError("Unsupported fingerprint algorithm.")
    if set(fingerprints["tables"]) != set(counts) or set(schema["tables"]) != set(counts):
        raise RuntimeError("Validation inventory mismatch.")
    for table, count in counts.items():
        entry = fingerprints["tables"][table]
        if entry["row_count"] != count or not re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]):
            raise RuntimeError("Invalid fingerprint metadata.")
    return fingerprints, schema


def ident(value):
    return "`" + value.replace("`", "``") + "`"


def validate_integrity(config, target, counts, fingerprints, schema):
    if fingerprints is not None:
        actual = get_data_fingerprints(config, sorted(counts), target)
        for table in counts:
            if actual[table] != fingerprints["tables"][table]["sha256"]:
                raise RuntimeError(f"Data fingerprint mismatch: {table}")
            ddl = mysql_query(config, f"SHOW CREATE TABLE {ident(table)};", target)
            expected = schema["tables"][table]
            if hashlib.sha256(ddl.encode("utf-8")).hexdigest() != expected["sha256"]:
                raise RuntimeError(f"Schema mismatch: {table}")
        defaults = mysql_query(config, "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=DATABASE();", target).split("\t")
        if defaults != [schema["character_set"], schema["collation"]]:
            raise RuntimeError("Database defaults mismatch.")
        print("Source fingerprints and table schemas: PASSED")
    else:
        print("Legacy backup: source fingerprints and exact schemas unavailable.")
    counters = mysql_query(config, "SELECT c.TABLE_NAME,c.COLUMN_NAME,t.AUTO_INCREMENT FROM information_schema.COLUMNS c JOIN information_schema.TABLES t ON c.TABLE_SCHEMA=t.TABLE_SCHEMA AND c.TABLE_NAME=t.TABLE_NAME WHERE c.TABLE_SCHEMA=DATABASE() AND c.EXTRA LIKE '%auto_increment%';", target)
    seen = set()
    for line in counters.splitlines():
        table, column, next_id = line.split("\t")
        maximum = mysql_query(config, f"SELECT MAX({ident(column)}) FROM {ident(table)};", target)
        if next_id == "NULL" or int(next_id) <= (0 if maximum == "NULL" else int(maximum)):
            raise RuntimeError(f"Unsafe AUTO_INCREMENT: {table}")
        if schema is not None and int(next_id) != schema["tables"][table]["auto_increment"]:
            raise RuntimeError(f"AUTO_INCREMENT mismatch: {table}")
        seen.add(table)
    if schema is not None and seen != {t for t,v in schema["tables"].items() if v["auto_increment"] is not None}:
        raise RuntimeError("AUTO_INCREMENT inventory mismatch.")
    print(f"AUTO_INCREMENT counters: {len(seen)} PASSED")
    rows = mysql_query(config, "SELECT CONSTRAINT_NAME,TABLE_NAME,COLUMN_NAME,REFERENCED_TABLE_SCHEMA,REFERENCED_TABLE_NAME,REFERENCED_COLUMN_NAME FROM information_schema.KEY_COLUMN_USAGE WHERE TABLE_SCHEMA=DATABASE() AND REFERENCED_TABLE_NAME IS NOT NULL ORDER BY TABLE_NAME,CONSTRAINT_NAME,ORDINAL_POSITION;", target)
    groups = {}
    for line in rows.splitlines():
        name, child, col, parent_db, parent, parent_col = line.split("\t")
        if parent_db != target:
            raise RuntimeError("Cross-database foreign key detected.")
        groups.setdefault((name, child, parent), []).append((col, parent_col))
    for (_, child, parent), columns in groups.items():
        conditions = " AND ".join(f"c.{ident(c)}=p.{ident(p)}" for c,p in columns)
        nonnull = " AND ".join(f"c.{ident(c)} IS NOT NULL" for c,p in columns)
        sql = f"SELECT COUNT(*) FROM {ident(child)} c WHERE {nonnull} AND NOT EXISTS (SELECT 1 FROM {ident(parent)} p WHERE {conditions});"
        if int(mysql_query(config, sql, target)):
            raise RuntimeError(f"Orphan records: {child}")
    print(f"Foreign key constraints: {len(groups)} PASSED")


def require_empty_target(config, target):
    if mysql_query(config, "SELECT DATABASE();", target) != target:
        raise RuntimeError("Target database missing.")
    objects = mysql_query(config, "SELECT (SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE())+(SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE())+(SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA=DATABASE())+(SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE());", target)
    if int(objects) != 0:
        raise RuntimeError("Actual restoration requires an empty database.")


def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--backup-id",
        required=True,
        help="S3 database backup ID"
    )

    parser.add_argument("--mode", choices=["test", "actual"], default="test")
    parser.add_argument("--confirmation", default="")
    args = parser.parse_args()
    target = TEST_DB_NAME if args.mode == "test" else DB_NAME
    if args.mode == "actual" and args.confirmation != "RESTORE_ORIGINAL":
        raise RuntimeError("Explicit actual restoration confirmation required.")

    backup_id = args.backup_id

    backup_prefix = get_backup_prefix(backup_id)

    print("=" * 60)
    print(f"MEDISLOT DATABASE {args.mode.upper()} RESTORATION")
    print("=" * 60)

    print(f"Backup ID: {backup_id}")
    print(f"Original database: {DB_NAME}")
    print(f"Restoration target: {target}")

    with tempfile.TemporaryDirectory(
        prefix="medislot-restore-"
    ) as temp_directory:

        directory = Path(temp_directory)

        # Download backup files.
        download_backup(
            directory,
            backup_prefix
        )

        # Verify backup integrity.
        metadata, expected_counts = verify_backup(
            directory,
            backup_id,
            backup_prefix
        )

        fingerprints, schema = load_validation(directory, metadata, expected_counts)
        if args.mode == "actual" and schema is None:
            raise RuntimeError("Actual restoration requires a version 2 backup.")
        # Decompress SQL backup.
        sql_path = decompress_backup(
            directory,
            metadata
        )

        # Retrieve database credentials.
        credentials = get_database_credentials()

        config_path = create_mysql_config(
            directory,
            credentials
        )

        del credentials

        # Create separate test database.
        if args.mode == "test":
            create_test_database(config_path, schema)
        else:
            require_empty_target(config_path, target)
            # Require the retained test database to match this exact backup.
            validate_restored_data(config_path, expected_counts, TEST_DB_NAME)
            validate_integrity(config_path, TEST_DB_NAME, expected_counts, fingerprints, schema)
            defaults = mysql_query(config_path, "SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=DATABASE();", target).split("\t")
            if defaults != [schema["character_set"], schema["collation"]]:
                raise RuntimeError("Original database defaults mismatch.")

        # Create a temporary account restricted to the selected target schema.
        restore_credentials = create_restore_user(config_path, target)
        restore_username = restore_credentials["username"]
        try:
            restore_directory = directory / "restricted"
            restore_directory.mkdir(mode=0o700)
            restore_config_path = create_mysql_config(
                restore_directory, restore_credentials
            )
            del restore_credentials
            print(f"Verifying restricted access to: {target}", flush=True)
            verify_restore_permissions(restore_config_path, target)
            print(f"Starting SQL import into: {target}", flush=True)
            restore_database(restore_config_path, sql_path, target)
            restored_counts = validate_restored_data(
                restore_config_path, expected_counts, target
            )
            validate_integrity(restore_config_path, target, expected_counts, fingerprints, schema)
        finally:
            drop_restore_user(config_path, restore_username)

        print("\n" + "=" * 60)
        print(f"{args.mode.upper()} RESTORATION SUCCESSFUL")
        print("=" * 60)

        print(f"Backup ID: {backup_id}")
        print(f"Restored database: {target}")
        print(f"Total tables: {len(restored_counts)}")
        print(f"Total rows: {sum(restored_counts.values())}")
        print("Table inventory and row counts: PASSED")
        if args.mode == "test":
            print("Original database was not the restoration target.")


# ==========================================================
# 12. SCRIPT ENTRY POINT
# ==========================================================

if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        print(
            f"RESTORATION FAILED: {type(error).__name__}",
            flush=True
        )

        raise SystemExit(1)