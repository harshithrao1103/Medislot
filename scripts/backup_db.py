import os
import json
import gzip
import uuid
import shutil
import hashlib
import tempfile
import subprocess

from pathlib import Path
from datetime import datetime, timezone


# ==========================================================
# 1. CONFIGURATION
# ==========================================================

REGION = os.getenv("AWS_REGION", "us-east-1")

DB_HOST = os.getenv(
    "DB_HOST",
    "medislot-dev-mysql.cih6mussu4d6.us-east-1.rds.amazonaws.com"
)

DB_PORT = 3306
DB_NAME = "MediSlotDB"

SECRET_ARN = os.getenv(
    "DB_SECRET_ARN",
    "arn:aws:secretsmanager:us-east-1:598886663370:"
    "secret:rds!db-7965cd2d-1b15-4e64-a833-25dbdf003c25-Xf7c84"
)

BACKUP_BUCKET = os.getenv(
    "BACKUP_BUCKET",
    "medislot-dev-db-backups-598886663370-us-east-1"
)

CA_URL = (
    "https://truststore.pki.rds.amazonaws.com/"
    "global/global-bundle.pem"
)


# ==========================================================
# 2. EXECUTE COMMANDS
# ==========================================================

def run_command(command):
    return subprocess.check_output(
        command,
        text=True
    ).strip()


def aws_command(*args):
    return run_command([
        "aws",
        *args,
        "--region", REGION
    ])


# ==========================================================
# 3. RETRIEVE DATABASE CREDENTIALS
# ==========================================================

def get_database_credentials():

    response = aws_command(
        "secretsmanager",
        "get-secret-value",
        "--secret-id", SECRET_ARN,
        "--query", "SecretString",
        "--output", "text"
    )

    return json.loads(response)


# ==========================================================
# 4. CREATE SECURE MYSQL CONFIGURATION
# ==========================================================

def escape_option(value):
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )


def create_mysql_config(directory, credentials):

    config_path = directory / "mysql.cnf"
    ca_path = directory / "rds-global-bundle.pem"

    subprocess.run([
        "curl",
        "--fail",
        "--silent",
        "--show-error",
        "--location",
        CA_URL,
        "-o", str(ca_path)
    ], check=True)

    config = (
        "[client]\n"
        f'host="{escape_option(DB_HOST)}"\n'
        f"port={DB_PORT}\n"
        f'user="{escape_option(credentials["username"])}"\n'
        f'password="{escape_option(credentials["password"])}"\n'
        "ssl-mode=VERIFY_IDENTITY\n"
        f'ssl-ca="{escape_option(ca_path)}"\n'
    )

    fd = os.open(
        config_path,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600
    )

    with os.fdopen(fd, "w") as file:
        file.write(config)

    return config_path


# ==========================================================
# 5. EXECUTE MYSQL QUERIES
# ==========================================================

def mysql_query(config_path, query):

    return run_command([
        "mysql",
        f"--defaults-extra-file={config_path}",
        "--batch",
        "--skip-column-names",
        "--database", DB_NAME,
        "--execute", "SET SESSION information_schema_stats_expiry=0; " + query
    ])


# ==========================================================
# 6. COLLECT DATABASE TABLES
# ==========================================================

def get_tables(config_path):

    result = mysql_query(
        config_path,
        """
        SELECT TABLE_NAME
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME;
        """
    )

    return result.splitlines() if result else []


# ==========================================================
# 7. COLLECT EXACT ROW COUNTS
# ==========================================================

def get_row_counts(config_path, tables):

    row_counts = {}

    for table in tables:

        safe_table = table.replace("`", "``")

        result = mysql_query(
            config_path,
            f"SELECT COUNT(*) FROM `{safe_table}`;"
        )

        row_counts[table] = int(result)

    return row_counts


# ==========================================================
# 8. VALIDATE STORAGE ENGINES
# ==========================================================

def validate_storage_engines(config_path):

    result = mysql_query(
        config_path,
        """
        SELECT TABLE_NAME, ENGINE
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_TYPE = 'BASE TABLE'
          AND (ENGINE IS NULL OR ENGINE <> 'InnoDB');
        """
    )

    if result:
        raise RuntimeError(
            "Non-InnoDB tables detected. "
            "Transactional backup consistency cannot be guaranteed."
        )


# ==========================================================
# 9. CREATE SQL DATABASE BACKUP
# ==========================================================

def create_database_dump(config_path, sql_path):

    command = [
        "mysqldump",
        f"--defaults-extra-file={config_path}",
        "--single-transaction",
        "--quick",
        "--no-tablespaces",
        "--set-gtid-purged=OFF",
        "--routines",
        "--triggers",
        "--events",
        "--hex-blob",
        "--skip-add-drop-table",
        "--default-character-set=utf8mb4",
        DB_NAME
    ]

    with open(sql_path, "wb") as output:

        subprocess.run(
            command,
            stdout=output,
            stderr=subprocess.DEVNULL,
            check=True
        )

    if sql_path.stat().st_size == 0:
        raise RuntimeError("Database dump is empty.")

    print("SQL database dump created successfully.")


# ==========================================================
# 10. COMPRESS SQL BACKUP
# ==========================================================

def compress_backup(sql_path, gzip_path):

    with open(sql_path, "rb") as source:

        with gzip.open(gzip_path, "wb") as destination:

            shutil.copyfileobj(source, destination)

    # Read the complete compressed file to verify gzip integrity.
    with gzip.open(gzip_path, "rb") as compressed:

        while compressed.read(1024 * 1024):
            pass

    print("Backup compressed successfully.")


# ==========================================================
# 11. GENERATE SHA-256 CHECKSUM
# ==========================================================

def calculate_checksum(file_path):

    sha256 = hashlib.sha256()

    with open(file_path, "rb") as file:

        for chunk in iter(
            lambda: file.read(1024 * 1024),
            b""
        ):
            sha256.update(chunk)

    return sha256.hexdigest()


# ==========================================================
# 12. UPLOAD FILE TO S3
# ==========================================================

def upload_to_s3(file_path, backup_prefix):

    destination = (
        f"s3://{BACKUP_BUCKET}/"
        f"{backup_prefix}/{file_path.name}"
    )

    aws_command(
        "s3", "cp",
        str(file_path),
        destination,
        "--sse", "AES256",
        "--only-show-errors"
    )

    print(f"Uploaded: {file_path.name}")

    return destination


# ==========================================================
# 13. VERIFY UPLOADED BACKUP
# ==========================================================

def verify_s3_backup(s3_path, local_path, expected_checksum):

    aws_command(
        "s3", "cp",
        s3_path,
        str(local_path),
        "--only-show-errors"
    )

    actual_checksum = calculate_checksum(local_path)

    if actual_checksum != expected_checksum:

        raise RuntimeError(
            "S3 backup checksum verification failed."
        )

    print(f"Checksum verified: {local_path.name}")


# ==========================================================
# 14. WRITE JSON FILE
# ==========================================================

def write_json(file_path, data):

    with open(file_path, "w", encoding="utf-8") as file:

        json.dump(data, file, indent=4)


# ==========================================================
# 15. MAIN BACKUP WORKFLOW
# ==========================================================

# ==========================================================
# SOURCE DATA AND SCHEMA VALIDATION
# ==========================================================

def get_data_fingerprints(config_path, tables, database=DB_NAME):
    fingerprints = {}
    for table in tables:
        command = [
            "mysqldump", f"--defaults-extra-file={config_path}",
            "--single-transaction", "--quick", "--no-tablespaces",
            "--set-gtid-purged=OFF", "--no-create-info", "--skip-triggers",
            "--skip-comments", "--compact", "--skip-extended-insert",
            "--order-by-primary", "--hex-blob", "--skip-add-locks",
            "--skip-disable-keys",
            "--default-character-set=utf8mb4",
            database, table
        ]
        digest = hashlib.sha256()
        # Stream data into the hash without logging patient records.
        with tempfile.TemporaryFile() as errors:
            with subprocess.Popen(command, stdout=subprocess.PIPE,
                                  stderr=errors) as process:
                for chunk in iter(lambda: process.stdout.read(1024 * 1024), b""):
                    digest.update(chunk)
                if process.wait() != 0:
                    raise RuntimeError(f"Fingerprint generation failed: {table}")
        fingerprints[table] = digest.hexdigest()
    return fingerprints


def get_schema_metadata(config_path, tables):
    database_defaults = mysql_query(config_path, """
        SELECT DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME
        FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = DATABASE();
    """).split("\t")
    charset, collation = database_defaults
    result = {"character_set": charset, "collation": collation, "tables": {}}
    for table in tables:
        safe_table = table.replace("`", "``")
        # SHOW CREATE includes the next AUTO_INCREMENT value, when applicable.
        ddl = mysql_query(config_path, f"SHOW CREATE TABLE `{safe_table}`;")
        counters = mysql_query(config_path, """
            SELECT TABLE_NAME, AUTO_INCREMENT
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE';
        """)
        counter_map = dict(line.split("\t", 1) for line in counters.splitlines())
        counter = counter_map[table]
        result["tables"][table] = {
            "show_create_table": ddl,
            "sha256": hashlib.sha256(ddl.encode("utf-8")).hexdigest(),
            "auto_increment": None if counter == "NULL" else int(counter)
        }
    return result


def validate_fingerprint_support(config_path):
    # Deterministic row ordering requires a primary key on every table.
    unsupported = mysql_query(config_path, """
        SELECT t.TABLE_NAME FROM information_schema.TABLES t
        WHERE t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = 'BASE TABLE'
        AND NOT EXISTS (SELECT 1 FROM information_schema.TABLE_CONSTRAINTS c
            WHERE c.TABLE_SCHEMA = t.TABLE_SCHEMA AND c.TABLE_NAME = t.TABLE_NAME
            AND c.CONSTRAINT_TYPE = 'PRIMARY KEY');
    """)
    if unsupported:
        raise RuntimeError("Tables without primary keys detected.")
    # This validation format covers base tables only; fail closed for other objects.
    objects = mysql_query(config_path, """
        SELECT (SELECT COUNT(*) FROM information_schema.TABLES
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE <> 'BASE TABLE')
             + (SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = DATABASE())
             + (SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE())
             + (SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA = DATABASE());
    """)
    if int(objects) != 0:
        raise RuntimeError("Unsupported non-table schema objects detected.")


def main():

    started_at = datetime.now(timezone.utc)

    backup_id = (
        started_at.strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:12]
    )

    backup_date = started_at.strftime("%Y-%m-%d")

    backup_prefix = (
        f"backups/{backup_date}/{backup_id}"
    )

    print("=" * 60)
    print("MEDISLOT DATABASE BACKUP")
    print("=" * 60)

    print(f"Database: {DB_NAME}")
    print(f"Backup ID: {backup_id}")
    print(f"S3 Bucket: {BACKUP_BUCKET}")

    # TemporaryDirectory automatically removes credentials
    # and backup files when execution finishes.

    with tempfile.TemporaryDirectory(
        prefix="medislot-backup-"
    ) as temp_directory:

        directory = Path(temp_directory)

        # Retrieve credentials
        credentials = get_database_credentials()

        config_path = create_mysql_config(
            directory,
            credentials
        )

        del credentials

        print("Database credentials retrieved successfully.")

        # Verify database version
        server_version = mysql_query(
            config_path,
            "SELECT VERSION();"
        )

        print(f"MySQL version: {server_version}")

        # Validate storage engines
        validate_storage_engines(config_path)

        # Collect table inventory
        tables = get_tables(config_path)

        if not tables:
            raise RuntimeError(
                "No database tables found. Backup aborted."
            )

        print(f"Total tables: {len(tables)}")

        validate_fingerprint_support(config_path)

        # Collect preliminary row counts
        row_counts_before = get_row_counts(
            config_path,
            tables
        )

        print("\nTable row counts:")

        for table, count in row_counts_before.items():
            print(f"  {table}: {count}")

        fingerprints_before = get_data_fingerprints(config_path, tables)
        schema_before = get_schema_metadata(config_path, tables)
        print("Source fingerprints and schema metadata collected.")

        # Prepare backup files
        sql_path = directory / f"{DB_NAME}.sql"
        gzip_path = directory / f"{DB_NAME}.sql.gz"

        metadata_path = directory / "metadata.json"
        row_counts_path = directory / "row_counts.json"
        checksum_path = directory / "checksum.sha256"

        # Create SQL dump
        create_database_dump(
            config_path,
            sql_path
        )

        # Check whether row counts changed during backup
        row_counts_after = get_row_counts(
            config_path,
            tables
        )

        if row_counts_before != row_counts_after:

            raise RuntimeError(
                "Database row counts changed during backup. "
                "Stop application writes and retry."
            )

        if get_tables(config_path) != tables:
            raise RuntimeError("Table inventory changed during backup.")
        validate_fingerprint_support(config_path)
        if get_data_fingerprints(config_path, tables) != fingerprints_before:
            raise RuntimeError("Source data changed during backup.")
        if get_schema_metadata(config_path, tables) != schema_before:
            raise RuntimeError("Source schema or counters changed during backup.")
        print("Before/after fingerprints and schema metadata match.")

        fingerprints_path = directory / "data_fingerprints.json"
        schema_path = directory / "schema_metadata.json"
        write_json(fingerprints_path, {
            "algorithm": "sha256-mysqldump-v1",
            "tables": {table: {"sha256": fingerprints_before[table],
                               "row_count": row_counts_before[table]}
                       for table in tables}
        })
        write_json(schema_path, schema_before)

        # Compress SQL file
        compress_backup(
            sql_path,
            gzip_path
        )

        # Generate checksum
        checksum = calculate_checksum(gzip_path)

        # Save row counts
        write_json(
            row_counts_path,
            row_counts_before
        )

        # Save checksum
        checksum_path.write_text(
            f"{checksum}  {gzip_path.name}\n",
            encoding="utf-8"
        )

        # Generate backup metadata
        metadata = {
            "backup_id": backup_id,
            "database": DB_NAME,
            "database_host": DB_HOST,
            "mysql_version": server_version,
            "backup_started_at": started_at.isoformat(),
            "backup_completed_at": (
                datetime.now(timezone.utc).isoformat()
            ),
            "region": REGION,
            "table_count": len(tables),
            "tables": tables,
            "total_rows": sum(row_counts_before.values()),
            "sql_size_bytes": sql_path.stat().st_size,
            "compressed_size_bytes": gzip_path.stat().st_size,
            "sha256": checksum,
            "s3_bucket": BACKUP_BUCKET,
            "s3_prefix": backup_prefix,
            "row_counts_before_after_match": True,
            "backup_format_version": 2,
            "data_fingerprints_before_after_match": True,
            "schema_before_after_match": True,
            "validation_file_sha256": {
                fingerprints_path.name: calculate_checksum(fingerprints_path),
                schema_path.name: calculate_checksum(schema_path),
                row_counts_path.name: calculate_checksum(row_counts_path)
            },
            "restore_tested": False
        }

        write_json(
            metadata_path,
            metadata
        )

        # Upload and verify each backup file
        backup_files = [
            gzip_path,
            row_counts_path,
            checksum_path,
            metadata_path,
            fingerprints_path,
            schema_path
        ]

        for file_path in backup_files:

            s3_path = upload_to_s3(
                file_path,
                backup_prefix
            )

            verify_s3_backup(
                s3_path,
                directory / f"verified-{file_path.name}",
                calculate_checksum(file_path)
            )

        # Publish success marker only after verification
        success_path = directory / "_SUCCESS"

        success_path.write_text(
            backup_id + "\n",
            encoding="utf-8"
        )

        upload_to_s3(
            success_path,
            backup_prefix
        )

        print("\n" + "=" * 60)
        print("DATABASE BACKUP SUCCESSFUL")
        print("=" * 60)

        print(f"Backup ID: {backup_id}")
        print(f"Total tables: {len(tables)}")
        print(f"Total rows: {sum(row_counts_before.values())}")
        print(f"SHA-256: {checksum}")
        print(
            f"Backup location: "
            f"s3://{BACKUP_BUCKET}/{backup_prefix}/"
        )


# ==========================================================
# 16. SCRIPT ENTRY POINT
# ==========================================================

if __name__ == "__main__":

    try:
        main()

    except Exception as error:

        print(
            f"BACKUP FAILED: {type(error).__name__}",
            flush=True
        )

        raise SystemExit(1)