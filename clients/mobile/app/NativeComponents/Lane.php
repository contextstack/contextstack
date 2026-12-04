<?php

namespace App\NativeComponents;

use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use App\Client\Json;
use App\Native\DirectorScreen;
use App\Native\LandRequests;
use Illuminate\View\View;
use Native\Mobile\Attributes\Poll;

/**
 * One task lane (CLIENT-API.md: jobs, intents, runs and decisions): its state, the model it runs on and why (the
 * router's `meta.route` when it chose), where it works, the check's verdict, the other jobs of the lane, and the
 * phone's actions: approve or reject the finished run, cancel a job that is still going, and ask to land it when the
 * job's `actions.land` says so (CLIENT-API.md "Request landing from a job"). The land request's stage is followed on
 * the screen's own refresh; an owner confirms the pin from Waiting. A red request can be retried (a new request, followed
 * like one just asked for) or sent back (a new job on the lane) when its own `actions` says so. Each action keeps one
 * Idempotency-Key until it is recorded.
 */
class Lane extends DirectorScreen
{
    public string $jobId = '';

    /** @var array<string, mixed> */
    public array $job = [];

    /** @var array<string, mixed> */
    public array $intent = [];

    /** @var array<string, mixed> the job's latest run, or empty */
    public array $run = [];

    /** @var array<string, mixed> the run's decision receipt, or empty */
    public array $receipt = [];

    /** @var list<array{job_id: string, state: string, phase: string}> every job of the lane, oldest first */
    public array $attempts = [];

    /** @var array<string, mixed> the job's newest land request (`GET land-requests/{id}`), or empty */
    public array $landRequest = [];

    /** When this screen first saw its land request expire while landing (Unix seconds), for the safety cap only. */
    public ?int $lateOutcomeSince = null;

    /** The red request a retry replaced: while the job still names it, the screen follows the new one instead. */
    public string $retriedLandId = '';

    /** The owner's optional note for a send-back, at most SendBackNoteMax bytes. */
    public string $sendBackNote = '';

    /** The job a send-back made, to link to its lane, or empty. */
    public string $sentBackJobId = '';

    /** The Director refused a lost send-back when it was asked again: it never arrived. The note is kept. */
    public bool $sendBackUndelivered = false;

    /** The red request already sent back from this screen: Send back is not offered for it again. */
    public string $sentBackFrom = '';

    /**
     * The note of a send-back whose answer was lost, or null. Until the Director answers, the note cannot change, so
     * asking again repeats the same request under the same key and never starts a second job.
     */
    public ?string $sendBackPending = null;

    /** The red request that lost send-back was for: asking again goes to it, whatever the job names by then. */
    public string $sendBackPendingId = '';

    /** The credential this screen was opened with: the note and a lost send-back are its own, and go when it does. */
    public string $sendBackAs = '';

    /** The job shown as sent back was made by an earlier press whose answer was lost, not by the last one. */
    public bool $sentBackEarlier = false;

    public const int SendBackNoteMax = 4000;

    public const string SendBackUndelivered = 'This failed land can no longer be sent back. The Director has no record of your Send back.';

    public const string SendBackSignedOut = 'You were signed out before the Director answered your Send back, so it may or may not have arrived. It can\'t be checked from here.';

    public const string SendBackUnknown = 'The answer to your Send back was lost, and this failed land does not offer Send back now. Check whether it arrived: if it did, you get its job. If it did not and can still be sent, this sends it. It never starts a second job.';

    public string $cancelKey = '';

    public string $decisionKey = '';

    public bool $loaded = false;

    public function mount(): void
    {
        $this->jobId = Json::string($this->param('id'));
        $this->sendBackAs = (string) app(ConnectionStore::class)->credentialId();
        $this->cancelKey = DirectorClient::newKey();
        $this->decisionKey = DirectorClient::newKey();
        $this->refresh();
    }

    public function onResume(): void
    {
        $this->refresh();
    }

    /**
     * The fallback for the event stream: every 10 seconds while it is not live, every minute while it is.
     */
    #[Poll(10000)]
    public function poll(): void
    {
        if ($this->pollDue()) {
            $this->refresh();
        }
    }

    /**
     * This lane's job, its intent and the intent's other attempts, its runs, decisions and cancels, its land request,
     * and its runs' live output and land records.
     *
     * @param  array<string, mixed>  $data
     */
    protected function followsStream(string $name, array $data): bool
    {
        if (in_array($name, ['run_event', 'run.land', 'land_request.updated'], true)) {
            return ($data['job_id'] ?? null) === $this->jobId;
        }
        if ($name !== 'change') {
            return false;
        }
        $record = Json::record($data['record'] ?? null);
        $intentId = Json::string($this->job['intent_id'] ?? null);

        return match ($data['kind'] ?? null) {
            'job' => ($data['id'] ?? null) === $this->jobId || ($intentId !== '' && ($record['intent_id'] ?? null) === $intentId),
            'intent' => $intentId !== '' && ($data['id'] ?? null) === $intentId,
            'run', 'decision', 'cancel' => ($record['job_id'] ?? null) === $this->jobId,
            default => false,
        };
    }

    public function refresh(): void
    {
        $this->attempt(function (DirectorClient $director): void {
            $answer = $director->get('jobs/'.rawurlencode($this->jobId));
            $this->job = Json::record($answer['job'] ?? $answer);

            $intentId = Json::string($this->job['intent_id'] ?? null);
            if ($intentId !== '') {
                $bundle = $director->get('intents/'.rawurlencode($intentId));
                $this->intent = Json::record($bundle['intent'] ?? null);
                $jobs = Json::records($bundle['jobs'] ?? null);
                usort($jobs, fn (array $a, array $b): int => strcmp(Json::string($a['created_at'] ?? null), Json::string($b['created_at'] ?? null)));
                $this->attempts = array_map(fn (array $job): array => [
                    'job_id' => Json::string($job['job_id'] ?? null),
                    'state' => Json::string($job['state'] ?? null),
                    'phase' => Json::string(Json::record($job['meta'] ?? null)['phase'] ?? null),
                ], $jobs);
                $this->run = $this->latestRun(Json::records($bundle['runs'] ?? null));
            }

            $runId = Json::string($this->run['run_id'] ?? null);
            $this->receipt = $runId !== '' && is_array($this->run['decision'] ?? null)
                ? Json::record($director->find('runs/'.rawurlencode($runId).'/decision'))
                : [];
            $this->followLandRequest($director);
            $this->loaded = true;
        });
    }

    /**
     * Read the job's newest land request named by `land_request`, again on each refresh until its stage is final.
     * A page load only reads; it never asks for a land to find one.
     */
    private function followLandRequest(DirectorClient $director): void
    {
        // The request just asked for is followed even before the job record names it.
        $id = Json::string(Json::record($this->job['land_request'] ?? null)['id'] ?? null, Json::string($this->landRequest['id'] ?? null));
        // After a retry, the job may still name the red request until the Director records the new one.
        if ($id !== '' && $id === $this->retriedLandId && Json::string($this->landRequest['id'] ?? null) !== '') {
            $id = Json::string($this->landRequest['id'] ?? null);
        }
        if ($id === '') {
            $this->landRequest = [];

            return;
        }
        // A red request is read again too: its `retry` and `send_back` actions change as the lane moves on.
        if (Json::string($this->landRequest['id'] ?? null) === $id && LandRequests::finished($this->landRequest) && ! $this->awaitingLateOutcome()
            && LandRequests::stage($this->landRequest) !== 'red') {
            return;
        }
        $request = $director->find('land-requests/'.rawurlencode($id));
        $this->landRequest = $request ?? Json::record($this->job['land_request'] ?? null);
    }

    /**
     * An expiry while landing can still move once, to landed or red, when the claiming node reports its outcome late
     * (CLIENT-API.md `expired`). The screen reads it again on each refresh (which reads the job too) until the Director
     * ends the wait: the request leaves `expired`, or the job's `actions.land` turns true. A safety cap stops it if
     * neither comes.
     */
    public function awaitingLateOutcome(): bool
    {
        if (! LandRequests::expiredWhileLanding($this->landRequest) || self::action($this->job, 'land')) {
            return false;
        }
        $this->lateOutcomeSince ??= now()->getTimestamp();

        return now()->getTimestamp() - $this->lateOutcomeSince < LandRequests::LateOutcomeSafetyCap;
    }

    /**
     * The Land button shows only when the job's `actions.land` is true: the Director alone says whether asking now
     * would succeed for this caller. It sets it false while a request is on its way, and for 30 minutes after an
     * expiry while landing, so this screen adds no rule of its own.
     */
    public function canLand(): bool
    {
        return self::action($this->job, 'land');
    }

    /**
     * Ask the Director to land this job (POST jobs/{id}/land, no body); asking again returns the same request.
     */
    public function requestLand(): void
    {
        if (! $this->canLand()) {
            return;
        }
        $action = 'land:'.$this->jobId;
        try {
            $answer = $this->director()->write('jobs/'.rawurlencode($this->jobId).'/land', [], $this->keyFor($action));
        } catch (DirectorUnavailable $failure) {
            // This route takes no key: what there is now is the answer, so it is read, and never asked again for them.
            $this->answered($action);
            $read = $this->reread(fn () => $this->refresh());
            if ($this->signedOut) {
                return;
            }
            $this->problem = $this->sayLost($failure, 'the land may not have been asked for', $read
                ? 'This screen shows what the Director has now; ask again only if no new land request shows.'
                : 'What the Director has now could not be read: pull to refresh before asking again.');

            return;
        } catch (DirectorRefused $refused) {
            $this->answered($action);
            $problem = $this->refused($refused);
            $this->refresh();
            $this->problem = $problem;

            return;
        }

        $this->answered($action);
        $this->landRequest = $answer->body;
        $this->problem = '';
        $this->refresh();
    }

    /**
     * Retry is offered only when the red request's own `actions.retry` is true.
     */
    public function canRetryLand(): bool
    {
        return LandRequests::stage($this->landRequest) === 'red' && self::action($this->landRequest, 'retry');
    }

    /**
     * Send back is offered only when the red request's own `actions.send_back` is true, and not again for a request
     * already sent back from this screen.
     */
    public function canSendBack(): bool
    {
        return LandRequests::stage($this->landRequest) === 'red' && self::action($this->landRequest, 'send_back')
            && Json::string($this->landRequest['id'] ?? null) !== $this->sentBackFrom
            && ($this->sendBackPending === null || Json::string($this->landRequest['id'] ?? null) === $this->sendBackPendingId);
    }

    /**
     * Retry a red land (POST land-requests/{id}/retry, `{}`): the Director pins again in a new request and keeps the
     * red one. The screen then follows the new request as it does one just asked for with Land.
     */
    public function retryLand(): void
    {
        if (! $this->canRetryLand()) {
            return;
        }
        $id = Json::string($this->landRequest['id'] ?? null);
        $action = 'land-retry:'.$id;
        try {
            $answer = $this->director()->write('land-requests/'.rawurlencode($id).'/retry', [], $this->keyFor($action));
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, 'the retry may not have arrived', 'Retrying again is safe.');

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->status >= 500) {
                // A 5xx may follow a recorded write (a proxy's 502): unknown, so the key stays.
                $this->problem = $this->refused($refused).' The retry may have arrived. Retrying again is safe.';

                return;
            }
            $this->answered($action);
            $this->refusedOnRed($refused, $id);

            return;
        }

        $this->answered($action);
        $this->retriedLandId = $id;
        $this->landRequest = $answer->body;
        $this->problem = '';
        $this->refresh();
    }

    /**
     * Send a red land back as a new job on the same task and lane (POST land-requests/{id}/send-back), with the
     * owner's optional note. The Director writes the red land, its failing rules and output tail into the job's note.
     *
     * While an earlier answer is lost, this repeats that same request byte for byte: its id, note and Idempotency-Key.
     * The Director looks the key up before it asks whether the lane moved on, so a recorded write answers with the job
     * it made. It is proof only when a red request answers 409 `conflict` or `intent_finished` that it never arrived;
     * every other refusal may come before the key is looked up and proves nothing. A newer job on the lane may be
     * anyone's. This one press goes out while `actions.send_back` is false, on purpose: the owner asked for it, the
     * screen says it may send, and the Director alone decides. A refresh never sends it.
     */
    public function sendBackLand(): void
    {
        $this->dropAnothersSendBack();
        $asked = $this->sendBackPending;
        if ($this->signedOut || ($asked === null && ! $this->canSendBack())) {
            return;
        }
        $note = trim($this->sendBackNote);
        if ($asked !== null && $note !== $asked) {
            $this->sendBackNote = $asked;
            $this->problem = 'The earlier send-back may already have arrived, so its note is put back and stays as it was until the Director answers. Send back again to finish it; it will not start a second job.';

            return;
        }
        if (strlen($note) > self::SendBackNoteMax) {
            $this->problem = 'The note is too long: keep it to 4,000 bytes. Nothing was sent.';

            return;
        }
        $id = $asked !== null ? $this->sendBackPendingId : Json::string($this->landRequest['id'] ?? null);
        $action = 'land-send-back:'.$id;
        // Byte for byte what was sent before: the Director's record of the key covers the note.
        $note = $asked ?? $note;
        $wasRed = false;
        try {
            $wasRed = $asked !== null && $this->readsRed($id);
            $answer = $this->director()->write('land-requests/'.rawurlencode($id).'/send-back', $note !== '' ? ['note' => $note] : [], $this->keyFor($action));
        } catch (DirectorUnavailable $failure) {
            $this->sendBackLost($id, $note, $this->sayLost($failure, 'the send-back may not have arrived'));

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->status >= 500) {
                $this->sendBackLost($id, $note, $this->refused($refused).' The send-back may have arrived.');
            } elseif ($asked !== null && $wasRed && $refused->status === 409 && in_array($refused->errorCode, ['conflict', 'intent_finished'], true)) {
                $this->answered($action);
                $this->sendBackPending = null;
                $this->sendBackPendingId = '';
                $this->sendBackUndelivered = true;
                $this->refusedOnRed($refused, $id);
                $this->problem = '';
            } else {
                if ($asked === null) {
                    $this->answered($action);
                }
                // A lost one stays lost, with its note and key.
                $this->refusedOnRed($refused, $id);
            }

            return;
        }

        $this->answered($action);
        $this->sentBackEarlier = $asked !== null && $answer->replayed;
        $this->sentBackJobId = Json::string($answer->body['job_id'] ?? null);
        $this->sentBackFrom = $id;
        $this->sendBackPending = null;
        $this->sendBackPendingId = '';
        $this->sendBackUndelivered = false;
        $this->sendBackNote = '';
        $this->problem = '';
        $this->refresh();
    }

    /**
     * Whether the Director says this request is red now. It answers a request that is not red with the same 409
     * before it looks the key up, so only then can a 409 mean a lost send-back never arrived.
     */
    private function readsRed(string $id): bool
    {
        try {
            return LandRequests::stage($this->director()->find('land-requests/'.rawurlencode($id)) ?? []) === 'red';
        } catch (DirectorRefused $refused) {
            if ($refused->status === 401) {
                throw $refused;
            }

            return false;
        }
    }

    /**
     * After this device has paired anew or been forgotten, an earlier credential's note is not shown or sent.
     */
    private function dropAnothersSendBack(): void
    {
        try {
            $now = (string) app(ConnectionStore::class)->resolve()->credentialId;
        } catch (NotConnected) {
            $now = '';
        } catch (TokenUnreadable) {
            // Not known just now, which is not another credential.
            return;
        }
        if ($now === $this->sendBackAs) {
            return;
        }
        $known = $this->sendBackAs !== '';
        $this->sendBackAs = $now;
        if (! $known) {
            return;
        }
        $this->sendBackNote = '';
        $this->sendBackPending = null;
        $this->sendBackPendingId = '';
        $this->sendBackUndelivered = false;
        $this->sentBackJobId = '';
    }

    /**
     * Whether a lost send-back can only be checked: its red request no longer offers Send back.
     */
    public function sendBackUnknown(): bool
    {
        return $this->sendBackPending !== null && ! $this->signedOut && ! $this->canSendBack();
    }

    /**
     * No answer, or a 5xx (which may follow a recorded write): the send-back may have arrived. Keep its id, note and key.
     */
    private function sendBackLost(string $id, string $note, string $why): void
    {
        $this->sendBackPending = $note;
        $this->sendBackPendingId = $id;
        $this->problem = $why.' Sending again with the same note is safe.';
    }

    /**
     * A refused retry or send-back: show the Director's reason, and read the lane and the request again (a 409 means
     * the request is no longer red or the lane moved on).
     */
    private function refusedOnRed(DirectorRefused $refused, string $id): void
    {
        $problem = $this->refused($refused);
        if ($refused->status === 401) {
            return;
        }
        $this->refresh();
        $this->attempt(function (DirectorClient $director) use ($id): void {
            $request = $director->find('land-requests/'.rawurlencode($id));
            if ($request !== null && Json::string($this->landRequest['id'] ?? null) === $id) {
                $this->landRequest = $request;
            }
        });
        $this->problem = $problem;
    }

    /**
     * Open the land request in Waiting, where an owner reviews the pin and confirms it.
     */
    public function reviewLandPin(): void
    {
        $id = Json::string($this->landRequest['id'] ?? null);
        if ($id !== '') {
            $this->openLink('approval', $id);
        }
    }

    public function mayConfirmLand(): bool
    {
        return LandRequests::stage($this->landRequest) === 'waiting_on_owner' && $this->mayDecideApproval($this->landRequest);
    }

    public function approveRun(): void
    {
        $this->decide('approve');
    }

    public function rejectRun(): void
    {
        $this->decide('reject');
    }

    public function cancelJob(): void
    {
        try {
            $this->director()->write('jobs/'.rawurlencode($this->jobId).'/cancel', [], $this->cancelKey);
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, 'the cancel may not have arrived', 'Asking again is safe.', fn () => $this->refresh());

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->is('idempotency_conflict')) {
                $this->cancelKey = DirectorClient::newKey();
            }
            $this->refresh();
            $this->problem = $refused->is('job_finished') ? 'The job is already over; there is nothing to cancel.' : $refused->explain();

            return;
        }

        $this->cancelKey = DirectorClient::newKey();
        $this->problem = '';
        $this->refresh();
    }

    public function title(): string
    {
        return Json::string($this->intent['title'] ?? null, Json::string($this->intent['task'] ?? null, 'Task lane'));
    }

    /**
     * @return array{model: string, reason: string}
     */
    public function modelRoute(): array
    {
        $route = Json::record(Json::record($this->job['meta'] ?? null)['route'] ?? null);
        $model = Json::string($route['model'] ?? null);

        return [
            'model' => $model !== '' ? $model : Json::string(Json::record($this->intent['meta'] ?? null)['model'] ?? null),
            'reason' => Json::string($route['reason'] ?? null),
        ];
    }

    public function where(): string
    {
        $meta = Json::record($this->intent['meta'] ?? null);
        $repo = Json::string($meta['repo'] ?? null);

        return $repo !== '' ? $repo.'/'.Json::string($meta['lane'] ?? null) : 'scratch workspace';
    }

    /**
     * The planning job of an Auto or plan-first lane: it writes a plan and changes no code, so it is never landed.
     */
    public function planning(): bool
    {
        return Json::string(Json::record($this->job['meta'] ?? null)['phase'] ?? null) === 'planning';
    }

    /**
     * Cancel is offered while the job is going, and again once a cancel is applied but the job has not ended: the
     * second request finishes a job that never reports (CLIENT-API.md §6.2).
     */
    public function canCancel(): bool
    {
        $state = $this->cancelState();

        return ! $this->finished() && ($state === '' || $state === 'applied')
            && self::action($this->job, 'cancel');
    }

    public function finished(): bool
    {
        return in_array($this->job['state'] ?? null, ['done', 'error'], true);
    }

    public function cancelState(): string
    {
        return Json::string(Json::record($this->job['cancel'] ?? null)['state'] ?? null);
    }

    public function canDecide(): bool
    {
        return $this->run !== [] && $this->receipt === [] && ! $this->landed()
            && self::action($this->run, 'decide');
    }

    public function landed(): bool
    {
        return Json::string(Json::record($this->job['land'] ?? null)['state'] ?? null) === 'landed';
    }

    /**
     * A land from the command line (`cs land`) that failed or was refused, read-only: the job's own `land` record,
     * shown only when the job has no land request (a request shows its own status instead).
     *
     * @return array{heading: string, reason: string}|null
     */
    public function commandLineLandFailure(): ?array
    {
        if (($this->job['land_request'] ?? null) !== null || $this->landRequest !== []) {
            return null;
        }
        $land = Json::record($this->job['land'] ?? null);
        $heading = match (Json::string($land['state'] ?? null)) {
            'failed' => 'Landing failed',
            'refused' => 'Landing was refused',
            default => null,
        };
        if ($heading === null) {
            return null;
        }
        $reason = trim(Json::string($land['reason'] ?? null));

        return ['heading' => $heading, 'reason' => $reason !== '' ? $reason : 'No reason was recorded.'];
    }

    public function render(): View
    {
        $this->dropAnothersSendBack();

        return view('native.lane');
    }

    private function decide(string $decision): void
    {
        $runId = Json::string($this->run['run_id'] ?? null);
        if ($runId === '' || ! $this->canDecide()) {
            return;
        }

        try {
            $this->director()->write('runs/'.rawurlencode($runId).'/decision', ['decision' => $decision], $this->decisionKey);
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, 'the decision may not have arrived', 'Deciding again is safe.', fn () => $this->refresh());

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->is('idempotency_conflict')) {
                $this->decisionKey = DirectorClient::newKey();
            }
            $this->refresh();
            $this->problem = $refused->is('already_decided') ? 'Someone has already decided this run.' : $refused->explain();

            return;
        }

        $this->decisionKey = DirectorClient::newKey();
        $this->problem = '';
        $this->refresh();
    }

    /**
     * The job's own run, or the newest of its runs.
     *
     * @param  list<array<string, mixed>>  $runs
     * @return array<string, mixed>
     */
    private function latestRun(array $runs): array
    {
        $byId = [];
        foreach ($runs as $run) {
            $byId[Json::string($run['run_id'] ?? null)] = $run;
        }

        $runId = Json::string($this->job['run_id'] ?? null);
        if ($runId === '') {
            $runIds = Json::strings($this->job['run_ids'] ?? null);
            $runId = $runIds !== [] ? $runIds[array_key_last($runIds)] : '';
        }

        return $byId[$runId] ?? [];
    }
}
