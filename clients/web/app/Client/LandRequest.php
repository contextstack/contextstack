<?php

namespace App\Client;

/**
 * A land request made from a job (CLIENT-API.md "Request landing from a job"): a `kind:"land"` action approval with a
 * `job_id` and no conversation. The node pins the commit, base, diff stat, path flags and check mode; the owner
 * confirms that pin by its `revision`; the land then follows to `landed` or `red`. `stage` is the one field that says
 * where it is. A conversation land (`job_id` absent) is not one of these and keeps its own rules.
 */
final class LandRequest
{
    /** The stages a request passes through when all goes well, in order. Later work adds stages here. */
    public const array Path = ['pinning', 'waiting_on_owner', 'approved', 'landing', 'landed'];

    /** The steps of a landing, in order, as the node reports them in `progress.step`. */
    public const array ProgressSteps = ['inspect', 'merge', 'gate', 'commit'];

    /**
     * Stages after which nothing changes, except an expiry while landing: the claiming node may still report its
     * outcome late, once, and move it to `landed` or `red` (CLIENT-API.md `expired`).
     */
    public const array Terminal = ['landed', 'red', 'refused', 'denied', 'expired'];

    /**
     * A safety cap, in seconds, on reading an expiry while landing. The Director decides when the wait ends (a late
     * outcome moves the request, or the job's `actions.land` turns true again); this only stops a page polling for ever
     * if neither ever happens.
     */
    public const int LateOutcomeSafetyCap = 3600;

    public static function is(mixed $approval): bool
    {
        return is_array($approval) && ($approval['kind'] ?? null) === 'land' && is_string($approval['job_id'] ?? null);
    }

    /**
     * The record's `stage`, the one field the status area reads (the Director is its source).
     *
     * @param  array<string, mixed>  $request
     */
    public static function stage(array $request): string
    {
        $stage = $request['stage'] ?? null;

        return is_string($stage) ? $stage : '';
    }

    /**
     * @param  array<string, mixed>  $request
     */
    public static function terminal(array $request): bool
    {
        return in_array(self::stage($request), self::Terminal, true);
    }

    public static function label(string $stage): string
    {
        return match ($stage) {
            'pinning' => __('Its machine pins the commit'),
            'waiting_on_owner' => __('Waiting for the owner to confirm the pin'),
            'approved' => __('Confirmed'),
            'landing' => __('Landing'),
            'landed' => __('Landed'),
            'red' => __('The land check failed'),
            'refused' => __('Landing was refused'),
            'denied' => __('Denied'),
            'expired' => __('Expired'),
            default => $stage,
        };
    }

    /**
     * The steps the status area lists: the path up to where the request is, or, when it left the path (red, refused,
     * denied, expired, or a stage this client does not know), the path up to there and then that stage.
     *
     * @param  array<string, mixed>  $request
     * @return list<array{stage: string, label: string, state: string}> state: done, current or ahead
     */
    public static function steps(array $request): array
    {
        $stage = self::stage($request);
        $at = array_search($stage, self::Path, true);
        if ($at !== false) {
            $steps = [];
            foreach (self::Path as $index => $step) {
                $state = match (true) {
                    $index < $at => 'done',
                    $index === $at => $stage === 'landed' ? 'done' : 'current',
                    default => 'ahead',
                };
                $steps[] = ['stage' => $step, 'label' => self::label($step), 'state' => $state];
            }

            return $steps;
        }

        // Off the path: denied and expired end before landing starts; red and refused end at the landing, and so
        // does an expiry once the node had claimed the land (its lease ran out without progress).
        $reached = match (true) {
            $stage === 'expired' && self::expiredWhileLanding($request) => 'landing',
            in_array($stage, ['denied', 'expired'], true) => 'waiting_on_owner',
            in_array($stage, ['red', 'refused'], true) => 'landing',
            default => null,
        };
        $steps = [];
        if ($reached !== null) {
            foreach (self::Path as $step) {
                if ($step === $reached) {
                    break;
                }
                $steps[] = ['stage' => $step, 'label' => self::label($step), 'state' => 'done'];
            }
        }
        $steps[] = ['stage' => $stage, 'label' => self::label($stage), 'state' => 'current'];

        return $steps;
    }

    /**
     * The landed commit: the last attempt's `commit`, else the record's.
     *
     * @param  array<string, mixed>  $request
     */
    public static function landedCommit(array $request): ?string
    {
        $last = self::lastAttempt($request);
        $commit = is_string($last['commit'] ?? null) && $last['commit'] !== '' ? $last['commit'] : ($request['commit'] ?? null);

        return is_string($commit) && $commit !== '' ? $commit : null;
    }

    /**
     * An expired request the node had already claimed: the Director expires a claimed land whose lease ran out without
     * progress and marks it `outcome.while_landing: true`. An expiry before the claim never carries the marker.
     *
     * @param  array<string, mixed>  $request
     */
    public static function expiredWhileLanding(array $request): bool
    {
        $outcome = $request['outcome'] ?? null;

        return self::stage($request) === 'expired' && is_array($outcome) && ($outcome['while_landing'] ?? null) === true;
    }

    /**
     * Why a request ended red, refused or expired: its `reason`, else the last attempt's, else `outcome.reason`.
     *
     * @param  array<string, mixed>  $request
     */
    public static function failureReason(array $request): ?string
    {
        $reason = $request['reason'] ?? null;
        if (! is_string($reason) || $reason === '') {
            $reason = self::lastAttempt($request)['reason'] ?? null;
        }
        if (! is_string($reason) || $reason === '') {
            $reason = is_array($request['outcome'] ?? null) ? ($request['outcome']['reason'] ?? null) : null;
        }

        return is_string($reason) && $reason !== '' ? $reason : null;
    }

    public static function stepLabel(string $step): string
    {
        return match ($step) {
            'inspect' => __('Inspecting the lane'),
            'merge' => __('Merging with main'),
            'gate' => __('Running the check'),
            'commit' => __('Committing'),
            default => $step,
        };
    }

    /**
     * The node's latest progress snapshot, typed: null until it reports one (or when it is not an object with a step).
     * `elapsed` is in words; `rules_done` is null when absent, as the current node leaves it out.
     *
     * @param  array<string, mixed>  $request
     * @return array{step: string, elapsed: ?string, rules_failed: int, rules_done: ?int}|null
     */
    public static function progress(array $request): ?array
    {
        $progress = $request['progress'] ?? null;
        if (! is_array($progress) || ! is_string($progress['step'] ?? null) || $progress['step'] === '') {
            return null;
        }
        $elapsed = $progress['elapsed_s'] ?? null;
        $failed = $progress['rules_failed'] ?? null;
        $done = $progress['rules_done'] ?? null;

        return [
            'step' => $progress['step'],
            'elapsed' => (is_int($elapsed) || is_float($elapsed)) && $elapsed >= 0 ? self::duration($elapsed) : null,
            'rules_failed' => is_int($failed) && $failed > 0 ? $failed : 0,
            'rules_done' => is_int($done) && $done >= 0 ? $done : null,
        ];
    }

    /**
     * The landing's steps with the reported one current and earlier ones done; a step this client does not know is
     * the only one listed, as its own word.
     *
     * @param  array{step: string}  $progress
     * @return list<array{step: string, label: string, state: string}>
     */
    public static function progressSteps(array $progress): array
    {
        $at = array_search($progress['step'], self::ProgressSteps, true);
        if ($at === false) {
            return [['step' => $progress['step'], 'label' => $progress['step'], 'state' => 'current']];
        }

        return array_map(fn (string $step, int $index): array => [
            'step' => $step,
            'label' => self::stepLabel($step),
            'state' => $index < $at ? 'done' : ($index === $at ? 'current' : 'ahead'),
        ], self::ProgressSteps, array_keys(self::ProgressSteps));
    }

    /**
     * Seconds in words: "45 s", "1 min 12 s", "2 h 5 min".
     */
    public static function duration(int|float $seconds): string
    {
        $whole = (int) floor($seconds);
        if ($whole < 60) {
            return __(':s s', ['s' => $whole]);
        }
        if ($whole < 3600) {
            return __(':m min :s s', ['m' => intdiv($whole, 60), 's' => $whole % 60]);
        }

        return __(':h h :m min', ['h' => intdiv($whole, 3600), 'm' => intdiv($whole % 3600, 60)]);
    }

    /**
     * What a red land says about itself: the reason, the failing rule messages (`failed`, up to 20) and the redacted
     * gate output (`output_tail`). Each is read from the failed attempt (the last of `outcome.attempts`), then
     * `outcome`, then the record. Absent or ill-typed fields come back empty.
     *
     * @param  array<string, mixed>  $request
     * @return array{reason: ?string, failed: list<string>, output_tail: ?string}
     */
    public static function redDetail(array $request): array
    {
        $outcome = is_array($request['outcome'] ?? null) ? $request['outcome'] : [];
        $sources = [self::lastAttempt($request), $outcome, $request];
        $pick = function (string $field, callable $usable) use ($sources): mixed {
            foreach ($sources as $source) {
                if (array_key_exists($field, $source) && $usable($source[$field])) {
                    return $source[$field];
                }
            }

            return null;
        };

        $reason = $pick('reason', fn (mixed $value): bool => is_string($value) && $value !== '');
        $failed = $pick('failed', fn (mixed $value): bool => is_array($value) && $value !== []);
        $tail = $pick('output_tail', fn (mixed $value): bool => is_string($value) && $value !== '');

        return [
            'reason' => is_string($reason) ? $reason : null,
            'failed' => is_array($failed) ? array_values(array_filter($failed, fn (mixed $line): bool => is_string($line) && $line !== '')) : [],
            'output_tail' => is_string($tail) ? $tail : null,
        ];
    }

    /**
     * @param  array<string, mixed>  $request
     * @return array<string, mixed>
     */
    private static function lastAttempt(array $request): array
    {
        $attempts = array_values(array_filter((array) ($request['outcome']['attempts'] ?? []), 'is_array'));

        return $attempts !== [] ? $attempts[array_key_last($attempts)] : [];
    }
}
