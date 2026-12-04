use super::*;
use rusqlite::types::Value;
use std::collections::BTreeSet;

fn required_rowid_tables() -> Result<BTreeSet<String>, Box<dyn std::error::Error>> {
    let src = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    let mut tables = BTreeSet::new();
    for path in scope_guard::sources(&src)? {
        if scope_guard::test_only_source(path.strip_prefix(&src)?) {
            continue;
        }
        for (_, literal) in scope_guard::rust_strings(&std::fs::read_to_string(path)?)? {
            tables.extend(scope_guard::rowid_tables(&literal));
        }
    }
    Ok(tables)
}

type Rows = Vec<Vec<Value>>;

fn rowids(db: &RawConnection, table: &str, keys: &str) -> rusqlite::Result<Rows> {
    let mut stmt = db.prepare(&format!(
        "SELECT rowid, {keys} FROM {table} WHERE rowid IN (101, 307) ORDER BY rowid DESC"
    ))?;
    let width = stmt.column_count();
    stmt.query_map([], |row| (0..width).map(|i| row.get(i)).collect())?
        .collect()
}

fn seed_legacy_rowids(db: &RawConnection) -> rusqlite::Result<()> {
    // The later insertion has the earlier timestamp and sorts first by key.
    // Sparse rowids catch rebuilds that preserve the order but renumber the rows.
    for (rowid, key, at) in [(101, "z", "2026-02-02"), (307, "a", "2026-01-01")] {
        db.execute_batch(&format!(
            "INSERT INTO nodes (id,name,token_hash,created_at) VALUES ({rowid},'{key}','{key}','{at}');
             INSERT INTO jobs (rowid,job_id,node_id,spec,task,trials,bundle_sha256,meta,state,created_at)
                 VALUES ({rowid},'{key}',101,'spec','task',1,'sha','{{}}','done','{at}');
             INSERT INTO runs (rowid,run_id,node_id,usage,received_at)
                 VALUES ({rowid},'{key}',101,'{{}}','{at}');
             INSERT INTO intents (rowid,intent_id,node,spec,task,trials,meta,bundle_sha256,created_by,created_at)
                 VALUES ({rowid},'{key}','z','spec','task',1,'{{}}','sha','owner','{at}');
             INSERT INTO decisions (rowid,decision_id,run_id,decision,decided_by,decided_at)
                 VALUES ({rowid},'{key}','{key}','accept','owner','{at}');
             INSERT INTO lands (rowid,land_id,run_id,state,repo,lane,main,landed_by,landed_at)
                 VALUES ({rowid},'{key}','{key}','landed','repo','lane','main','owner','{at}');
             INSERT INTO cancels (rowid,cancel_id,job_id,state,requested_by,requested_at)
                 VALUES ({rowid},'{key}','{key}','requested','owner','{at}');
             INSERT INTO projects (rowid,project_id,name,created_by,created_at)
                 VALUES ({rowid},'{key}','{key}','owner','{at}');
             INSERT INTO live_runs (rowid,run_id,node_id,job_id,confirmed,first_at,last_at)
                 VALUES ({rowid},'{key}',101,'{key}',1,'{at}','{at}');
             INSERT INTO conversations (rowid,conversation_id,node,spec,spec_version,model,
                 instructions_tokens,tools,created_by,created_at)
                 VALUES ({rowid},'{key}','z','spec','1','model',0,0,'owner','{at}');
             INSERT INTO summaries (rowid,summary_id,conversation_id,through_seq,job_id,state,requested_by,created_at)
                 VALUES ({rowid},'{key}','z',1,'{key}','done','owner','{at}');
             INSERT INTO job_budgets (rowid,job_id,state,trials,created_at)
                 VALUES ({rowid},'{key}','waiting',1,'{at}');
             INSERT INTO credentials (rowid,id,kind,name,token_hash,created_at)
                 VALUES ({rowid},'{key}','device','{key}','{key}','{at}');
             INSERT INTO pairings (rowid,code_hash,name,created_at,expires_at)
                 VALUES ({rowid},'{key}','{key}','{at}','{at}');
             INSERT INTO controls (rowid,control_id,node_id,kind,body,state,issued_at)
                 VALUES ({rowid},'{key}',101,'cancel','{{}}','requested','{at}');
             INSERT INTO schedules (rowid,schedule_key,node_id,schedule_id,schedule_revision,body,reported_at)
                 VALUES ({rowid},'{key}',101,'{key}',1,'{{}}','{at}');
             INSERT INTO schedule_changes (rowid,change_id,schedule_key,control_id,expect_revision,change,requested_by,requested_at)
                 VALUES ({rowid},'{key}','z','{key}',1,'{{}}','owner','{at}');
             INSERT INTO firings (rowid,node_id,firing_id,schedule_id,body,recorded_at,reported_at)
                 VALUES ({rowid},101,'{key}','z','{{}}','{at}','{at}');"
        ))?;
    }
    Ok(())
}

type RowidTable = (String, String, Option<String>);

fn discover_rowid_tables(db: &RawConnection) -> rusqlite::Result<Vec<RowidTable>> {
    let mut stmt = db.prepare(
        "SELECT t.name, printf('\"%w\"', t.name),
                (SELECT group_concat(printf('\"%w\"', name) ORDER BY pk)
                 FROM pragma_table_info(t.name) WHERE pk > 0)
         FROM pragma_table_list AS t
         WHERE t.schema = 'main' AND t.type = 'table' AND t.wr = 0
           AND t.name NOT LIKE 'sqlite_%'",
    )?;
    let tables = stmt.query_map([], |r| {
        Ok((
            r.get::<_, String>(0)?,
            r.get::<_, String>(1)?,
            r.get::<_, Option<String>>(2)?,
        ))
    })?;
    tables.collect()
}

fn check_rowids(
    db: &RawConnection,
    required: &mut BTreeSet<String>,
    expected: &mut Vec<(String, String, Rows)>,
) -> rusqlite::Result<()> {
    let version = user_version(db)?;
    for (table, keys, before) in expected.iter() {
        assert_eq!(
            &rowids(db, table, keys)?,
            before,
            "{table} after v{version}"
        );
    }
    for (name, table, keys) in discover_rowid_tables(db)? {
        if expected.iter().any(|(seen, _, _)| *seen == table) {
            continue;
        }
        let needed = required.remove(&name);
        let Some(keys) = keys else {
            assert!(!needed, "{table} needs a fixture key at v{version}");
            continue;
        };
        let rows = rowids(db, &table, &keys)?;
        if needed || !rows.is_empty() {
            assert_eq!(rows.len(), 2, "{table} fixture at v{version}");
            expected.push((table, keys, rows));
        }
    }
    Ok(())
}

#[test]
fn migrations_preserve_rowids() -> Result<(), Box<dyn std::error::Error>> {
    let mut required = required_rowid_tables()?;
    let tmp = tempfile::tempdir()?;
    let dir = &tmp.path().join("director");
    let mut db = legacy_fixture(dir, 1)?;
    seed_legacy_rowids(&db)?;

    // Discover seeded rowid tables and their record keys from each schema.
    let mut expected = Vec::new();
    check_rowids(&db, &mut required, &mut expected)?;
    for version in 2..=LAST_LEGACY_VERSION {
        apply_legacy_migrations(&mut db, version)?;
        if version == 5 {
            db.execute_batch(
                "INSERT INTO action_approvals (rowid,id,job_id,run_id,request,created_at)
                 VALUES (101,'z','z','z','{}','2026-02-02'), (307,'a','z','a','{}','2026-01-01');",
            )?;
        }
        check_rowids(&db, &mut required, &mut expected)?;
    }
    let scope = teams::migrate(&mut db, None)?;
    check_rowids(&db, &mut required, &mut expected)?;
    teams::migrate_identity(&mut db)?;
    check_rowids(&db, &mut required, &mut expected)?;
    land_requests::migrate(&mut db, &scope)?;
    db.execute(
        "INSERT INTO land_requests (rowid,org_id,approval_id,requested_by_member_id)
         VALUES (101,?1,'z',?2), (307,?1,'a',?2)",
        params![scope.org_id, scope.member_id],
    )?;
    check_rowids(&db, &mut required, &mut expected)?;
    teams::migrate_invites(&mut db)?;
    check_rowids(&db, &mut required, &mut expected)?;
    teams::migrate_sponsorship(&mut db)?;
    check_rowids(&db, &mut required, &mut expected)?;
    drop(db);

    // The normal opener applies all remaining migrations, including future versions.
    let store = Store::open(dir)?;
    check_rowids(store.db().raw(), &mut required, &mut expected)?;
    assert!(
        required.is_empty(),
        "missing rowid fixtures for {required:?}"
    );
    Ok(())
}
