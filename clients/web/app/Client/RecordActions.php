<?php

namespace App\Client;

/**
 * What the Director says this credential may do to one record: its `actions` booleans, as each kind applies
 * (CLIENT-API.md §3): intents `control` and `run_again`; jobs `cancel`; runs `decide`; conversations `control`,
 * `archive`, `adopt`, `post`, `brief`, `retry`, `regenerate_summary`, `delete` and `set_budget`; backlog items `edit`,
 * `start`, `done`, `reopen`, `drop` and `answer`; decision-log entries `edit`; projects `set_budget` and `heartbeat`; schedules `reassign`;
 * members `rename`, `reactivate`, `reissue`, `disable`, `set_role` and `recovery_codes`; credentials `revoke`;
 * approvals and attention `decide`, `answer`, `clear` and `control`. They alone decide whether a control shows: a record without `actions`,
 * or one that names no such action, shows none.
 */
final class RecordActions
{
    public static function allows(mixed $record, string $action): bool
    {
        $actions = is_array($record) ? ($record['actions'] ?? null) : null;

        return is_array($actions) && ($actions[$action] ?? null) === true;
    }
}
