<?php

namespace App\Native;

use App\Client\Json;

/**
 * Job-linked land requests (CLIENT-API.md "Request landing from a job"): a land asked for from a finished lane job,
 * outside any conversation. The node pins the commit, the owner confirms that pin by its revision, and the request's
 * `stage` follows the land through to landed or red.
 */
final class LandRequests
{
    /**
     * Every stage in the order a request moves through them, with the words the status area shows. `landing` adds
     * its steps and progress (`steps()`), `red` its failing rules and output tail.
     *
     * @var array<string, string>
     */
    public const array Stages = [
        'pinning' => 'The node is pinning the commit to land.',
        'waiting_on_owner' => 'Pinned. Waiting for an owner to confirm the pin.',
        'approved' => 'Confirmed. Waiting for the node to start the land.',
        'landing' => 'Landing: the node is checking and merging the lane.',
        'landed' => 'Landed.',
        'red' => 'The land went red.',
        'refused' => 'The node refused the land.',
        'denied' => 'Denied. Nothing was landed.',
        'expired' => 'Expired before it was confirmed. Nothing was landed.',
    ];

    /**
     * The steps of a land while its stage is `landing`, in the order the node runs them (`progress.step`).
     *
     * @var array<string, string>
     */
    public const array Steps = [
        'inspect' => 'Inspecting the lane',
        'merge' => 'Merging with main',
        'gate' => 'Running the check',
        'commit' => 'Committing',
    ];

    /** Stages after which the request no longer changes, except an expiry while landing (Lane::awaitingLateOutcome). */
    public const array Terminal = ['landed', 'red', 'refused', 'denied', 'expired'];

    /**
     * A safety cap, in seconds, on reading an expiry while landing. The Director decides when the wait ends (a late
     * outcome moves the request, or the job's `actions.land` turns true again); this only stops a screen reading for
     * ever if neither ever happens.
     */
    public const int LateOutcomeSafetyCap = 3600;

    public const string HostLine = 'This check runs on your Mac with your full permissions (host mode).';

    public const string StalePin = 'The lane changed since this was pinned; review the new pin.';

    /**
     * A land approval asked for from a job (`kind: "land"` with a `job_id`), not from a conversation.
     *
     * @param  array<string, mixed>  $approval
     */
    public static function is(array $approval): bool
    {
        return ActionApprovals::isLand($approval) && is_string($approval['job_id'] ?? null) && $approval['job_id'] !== '';
    }

    /**
     * @param  array<string, mixed>  $request
     */
    public static function stage(array $request): string
    {
        return Json::string($request['stage'] ?? null);
    }

    /**
     * @param  array<string, mixed>  $request
     */
    public static function finished(array $request): bool
    {
        return in_array(self::stage($request), self::Terminal, true);
    }

    /**
     * The stage in words; a stage this client does not know shows as its raw word.
     *
     * @param  array<string, mixed>  $request
     */
    public static function words(array $request): string
    {
        $stage = self::stage($request);
        if (self::expiredWhileLanding($request)) {
            return 'Expired while landing.';
        }

        return self::Stages[$stage] ?? ($stage !== '' ? $stage : 'Requested.');
    }

    /**
     * The landed commit: the last attempt's `commit`, or the record's own.
     *
     * @param  array<string, mixed>  $request
     */
    public static function landedCommit(array $request): string
    {
        $last = self::lastAttempt($request);

        return Json::string($last['commit'] ?? null) ?: Json::string($request['commit'] ?? null);
    }

    /**
     * An expired request the node had already claimed: the Director expires a claimed land whose lease ran out without
     * progress and marks it `outcome.while_landing: true`. An expiry before the claim never carries the marker.
     *
     * @param  array<string, mixed>  $request
     */
    public static function expiredWhileLanding(array $request): bool
    {
        return self::stage($request) === 'expired' && (Json::record($request['outcome'] ?? null)['while_landing'] ?? null) === true;
    }

    /**
     * Why it went red, was refused or expired: the record's `reason`, the last attempt's, or `outcome.reason`.
     *
     * @param  array<string, mixed>  $request
     */
    public static function reason(array $request): string
    {
        return Json::string($request['reason'] ?? null) ?: Json::string(self::lastAttempt($request)['reason'] ?? null)
            ?: Json::string(Json::record($request['outcome'] ?? null)['reason'] ?? null);
    }

    /**
     * Why a request waits on the owner rather than approving itself: the Director's `review_reason` (for a lead's
     * land, the eligibility condition it did not meet, such as "waiting for owner: check runs in host mode").
     *
     * @param  array<string, mixed>  $request
     */
    public static function waitingWhy(array $request): string
    {
        return Json::string($request['review_reason'] ?? null);
    }

    /**
     * What the status area shows under the stage: the sha once landed, the reason when red, refused or expired.
     *
     * @param  array<string, mixed>  $request
     */
    public static function detail(array $request): string
    {
        return match (self::stage($request)) {
            'landed' => self::landedCommit($request) !== '' ? 'Landed commit '.self::landedCommit($request) : '',
            'red', 'refused', 'expired' => self::reason($request),
            default => '',
        };
    }

    public static function short(string $commit): string
    {
        return substr($commit, 0, 12);
    }

    /**
     * @param  array<string, mixed>  $request
     */
    public static function hostMode(array $request): bool
    {
        return ($request['land_check'] ?? null) === 'host';
    }

    /**
     * The node's latest progress snapshot, or [] before it reports one. It stays after the outcome.
     *
     * @param  array<string, mixed>  $request
     * @return array<string, mixed>
     */
    public static function progress(array $request): array
    {
        return Json::record($request['progress'] ?? null);
    }

    /**
     * The land's steps while it is landing: each known step before the current one is done, the current one is
     * running, the rest wait. A step this client does not know shows as its raw word, running, after the known ones.
     *
     * @param  array<string, mixed>  $request
     * @return list<array{label: string, state: 'done'|'running'|'waiting'}>
     */
    public static function steps(array $request): array
    {
        $current = Json::string(self::progress($request)['step'] ?? null);
        $known = array_key_exists($current, self::Steps);
        $steps = [];
        $passed = $known;
        foreach (self::Steps as $step => $label) {
            if ($step === $current) {
                $steps[] = ['label' => $label, 'state' => 'running'];
                $passed = false;

                continue;
            }
            $steps[] = ['label' => $label, 'state' => $passed ? 'done' : 'waiting'];
        }
        if (! $known && $current !== '') {
            $steps[] = ['label' => $current, 'state' => 'running'];
        }

        return $steps;
    }

    /**
     * How long the land has run, as "1 min 12 s"; '' when the node has not said.
     *
     * @param  array<string, mixed>  $request
     */
    public static function elapsed(array $request): string
    {
        $seconds = self::progress($request)['elapsed_s'] ?? null;
        if ((! is_int($seconds) && ! is_float($seconds)) || ! is_finite((float) $seconds) || $seconds < 0) {
            return '';
        }
        $seconds = (int) floor((float) $seconds);
        if ($seconds < 60) {
            return $seconds.' s';
        }
        if ($seconds < 3600) {
            return intdiv($seconds, 60).' min '.($seconds % 60).' s';
        }

        return intdiv($seconds, 3600).' h '.intdiv($seconds % 3600, 60).' min';
    }

    /**
     * "N failing rules so far" once the check has seen a failing rule, else ''.
     *
     * @param  array<string, mixed>  $request
     */
    public static function rulesFailed(array $request): string
    {
        $failed = self::count(self::progress($request)['rules_failed'] ?? null);

        return $failed !== null && $failed > 0 ? $failed.' failing '.($failed === 1 ? 'rule' : 'rules').' so far' : '';
    }

    /**
     * "N rules done", only when the node sends `rules_done`.
     *
     * @param  array<string, mixed>  $request
     */
    public static function rulesDone(array $request): string
    {
        $done = self::count(self::progress($request)['rules_done'] ?? null);

        return $done !== null ? $done.' '.($done === 1 ? 'rule' : 'rules').' done' : '';
    }

    /**
     * The failing rule messages of a red land: the failed attempt's `failed`, else the outcome's, else the record's.
     *
     * @param  array<string, mixed>  $request
     * @return list<string>
     */
    public static function failedRules(array $request): array
    {
        foreach (self::redSources($request) as $source) {
            if (is_array($source['failed'] ?? null)) {
                return array_map(ActionApprovals::visible(...), Json::strings($source['failed']));
            }
        }

        return [];
    }

    /**
     * The end of the check's output for a red land (already redacted by the node), from the same places as
     * `failedRules()`; '' when none was sent. Not valid UTF-8 reads as ''.
     *
     * @param  array<string, mixed>  $request
     */
    public static function outputTail(array $request): string
    {
        foreach (self::redSources($request) as $source) {
            if (is_string($source['output_tail'] ?? null) && $source['output_tail'] !== '') {
                // Terminal colour codes go; any other invisible or text-reordering character shows as \u{…}, lines stay.
                $tail = (string) preg_replace('/\e\[[0-9;?]*[A-Za-z]/', '', $source['output_tail']);

                return (string) preg_replace_callback('/(?![\n\t])\p{C}/u', fn (array $m): string => sprintf('\\u{%04X}', mb_ord($m[0])), $tail);
            }
        }

        return '';
    }

    /**
     * Where red detail is read, in order: the failed (last) attempt, the outcome, the record.
     *
     * @param  array<string, mixed>  $request
     * @return list<array<string, mixed>>
     */
    private static function redSources(array $request): array
    {
        return [self::lastAttempt($request), Json::record($request['outcome'] ?? null), $request];
    }

    private static function count(mixed $value): ?int
    {
        return is_int($value) && $value >= 0 ? $value : null;
    }

    /**
     * @param  array<string, mixed>  $request
     * @return array<string, mixed>
     */
    private static function lastAttempt(array $request): array
    {
        $attempts = Json::records(Json::record($request['outcome'] ?? null)['attempts'] ?? null);

        return $attempts !== [] ? $attempts[array_key_last($attempts)] : [];
    }
}
