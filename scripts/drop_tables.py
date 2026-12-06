"""Controlled dev-only table deletion; requires externally enforced maintenance."""
import argparse
import tempfile
from pathlib import Path
from backup_db import (DB_NAME, DB_HOST, REGION, BACKUP_BUCKET, aws_command,
                       get_database_credentials, create_mysql_config,
                       validate_fingerprint_support, validate_storage_engines)
from restore_db import (TEST_DB_NAME, get_backup_prefix, download_backup,
                        verify_backup, load_validation, decompress_backup,
                        validate_restored_data, validate_integrity,
                        mysql_query, ident, require_empty_target)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--backup-id', required=True)
    parser.add_argument('--snapshot-id', required=True)
    parser.add_argument('--confirmation', default='')
    parser.add_argument('--maintenance-confirmed', action='store_true')
    parser.add_argument('--execute', action='store_true', help='Otherwise read-only preflight')
    args = parser.parse_args()
    if (DB_NAME, DB_HOST, REGION, BACKUP_BUCKET) != (
        'MediSlotDB', 'medislot-dev-mysql.cih6mussu4d6.us-east-1.rds.amazonaws.com',
        'us-east-1', 'medislot-dev-db-backups-598886663370-us-east-1'):
        raise RuntimeError('Unexpected dev target configuration.')
    if args.execute and (not args.maintenance_confirmed or
            args.confirmation != 'DROP_MEDISLOT_TABLES:' + args.backup_id):
        raise RuntimeError('Explicit maintenance and backup-specific confirmation required.')
    import json
    snapshot = json.loads(aws_command('rds', 'describe-db-snapshots',
        '--db-snapshot-identifier', args.snapshot_id, '--output', 'json'))['DBSnapshots']
    if len(snapshot) != 1 or snapshot[0]['Status'] != 'available' or snapshot[0]['DBInstanceIdentifier'] != 'medislot-dev-mysql' or snapshot[0]['SnapshotType'] != 'manual':
        raise RuntimeError('Available manual snapshot of dev RDS required.')
    with tempfile.TemporaryDirectory(prefix='medislot-drop-') as tmp:
        directory = Path(tmp)
        prefix = get_backup_prefix(args.backup_id)
        download_backup(directory, prefix)
        metadata, counts = verify_backup(directory, args.backup_id, prefix)
        fingerprints, schema = load_validation(directory, metadata, counts)
        if schema is None or fingerprints is None:
            raise RuntimeError('Version 2 backup required.')
        from datetime import datetime
        if datetime.fromisoformat(snapshot[0]['SnapshotCreateTime'].replace('Z', '+00:00')) < datetime.fromisoformat(metadata['backup_started_at'].replace('Z', '+00:00')):
            raise RuntimeError('Take a fresh manual snapshot after the final backup starts.')
        decompress_backup(directory, metadata)
        config = create_mysql_config(directory, get_database_credentials())
        validate_storage_engines(config)
        validate_fingerprint_support(config)
        for target in (TEST_DB_NAME, DB_NAME):
            validate_restored_data(config, counts, target)
            validate_integrity(config, target, counts, fingerprints, schema)
        external = mysql_query(config, "SELECT COUNT(*) FROM information_schema.KEY_COLUMN_USAGE WHERE REFERENCED_TABLE_SCHEMA=DATABASE() AND TABLE_SCHEMA<>DATABASE();", DB_NAME)
        if int(external):
            raise RuntimeError('External foreign keys reference original database.')
        print('Preflight passed. Tables:', ', '.join(sorted(counts)))
        if not args.execute:
            print('DRY RUN SUCCESSFUL: no tables deleted.')
            return
        # Maintenance must remain enforced externally throughout this operation.
        tables = ', '.join(ident(DB_NAME) + '.' + ident(t) for t in sorted(counts))
        mysql_query(config, 'SET SESSION FOREIGN_KEY_CHECKS=0; DROP TABLE ' + tables + '; SET SESSION FOREIGN_KEY_CHECKS=1;', DB_NAME)
        require_empty_target(config, DB_NAME)
        print('TABLE DELETION SUCCESSFUL: original database retained.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('TABLE DELETION FAILED:', type(error).__name__, flush=True)
        raise SystemExit(1)
