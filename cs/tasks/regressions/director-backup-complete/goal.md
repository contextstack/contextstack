# director-backup-complete

Demand: the owner is moving the Director to another machine, and a planning review
(2026-11) found `cs backup` skipped `state/director/objects/` and
`state/director/local-credential`, so a restore gave an incomplete Director.

Hermetically (temp HOME and state, a local fake S3 server, a built cs-director),
the check must show:

1. A restore into an empty folder opens in the Director at the same schema, with
   the same objects and a fresh local owner credential, in 0700 folders and 0600
   files. The restored database revokes the old credential and retains its row.
2. Neither the credential nor the recovery key appears in the backup target or in
   command output.
3. A later run uploads only new objects, and repairs a missing one.
4. `cs backup status` reports when the newest backup was taken and what it holds.
5. Restore refuses the live data folder, and leaves nothing behind for a damaged
   or missing object listed in the manifest, a foreign-key violation or a newer schema.
6. A database reference absent from the manifest requires `--allow-missing-objects`
   to restore. The recovery directory records the missing hashes. Archives without
   a manifest restore with a note about unverified object completeness.
7. Before swap-in, check the staged revision against the live database, including
   changes in its WAL. Older snapshots require explicit rollback acceptance and
   a device revocation warning. Equal or newer snapshots and fresh hosts pass.
