<?php

use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Exceptions\NotConnected;
use App\Client\LandRequest;
use App\Client\ListRecords;
use App\Client\LiveUpdates;
use App\Client\RecordActions;
use App\Client\RunEvidence;
use App\Livewire\ApprovalsPage;
use Livewire\Attributes\Layout;
use Livewire\Attributes\Locked;
use Livewire\Attributes\Title;

/*
 * One coding lane (job): live output, result summaries, cancel, decide, and land instructions, and the requests its
 * agent made beyond the sandbox (action approvals), with Approve and Deny for one that waits on the owner.
 */
new #[Layout('layouts::client')] #[Title('Task lane')] class extends ApprovalsPage
{
    #[Locked]
    public string $jobId = '';

    /** @var array<string, array{seq: int, text: string}> */
    #[Locked]
    public array $output = [];

    public string $cancelReason = '';

    #[Locked]
    public string $cancelKey = '';

    #[Locked]
    public string $decisionKey = '';

    public string $decisionNote = '';

    /** @var array<string, mixed> */
    #[Locked]
    public array $receipt = [];

    /** @var array{files: list<string>, added: int, removed: int}|null */
    #[Locked]
    public ?array $diff = null;

    #[Locked]
    public string $lastMessage = '';

    /** Whether the transcript was read (its final message may be empty): it is not downloaded again. */
    #[Locked]
    public bool $transcriptRead = false;

    /**
     * The run the decision receipt, diff stat and last message belong to. When the lane's primary run changes (a
     * later trial reports), they are read again for the new run, so the owner never decides on another run's evidence.
     */
    #[Locked]
    public string $evidenceRunId = '';

    /**
     * When this page first saw its land request expire while landing (Unix seconds): only for the safety cap
     * (LandRequest::LateOutcomeSafetyCap). The Director's records decide when the wait ends.
     */
    #[Locked]
    public ?int $lateOutcomeSince = null;

    /**
     * Every job on this lane, oldest first, when there is more than one: a retry is another job on the same intent.
     *
     * @var list<array{job_id: string, state: string}>
     */
    #[Locked]
    public array $attempts = [];

    /** One key per Retry attempt on the red land request, renewed once the Director answers it. */
    #[Locked]
    public string $retryLandKey = '';

    /** One key per Send back attempt on the red land request, renewed once the Director answers it. */
    #[Locked]
    public string $sendBackKey = '';

    /** The owner's note for Send back, added after what the Director writes about the red land. */
    public string $sendBackNote = '';

    /**
     * After Retry: the red request it was retried from and the new request. The page follows the new one until the job
     * names another request than the red one.
     */
    #[Locked]
    public string $retriedFrom = '';

    #[Locked]
    public string $retriedTo = '';

    /** The job Send back started, linked from the red land. */
    #[Locked]
    public string $sentBackJobId = '';

    /** The Director refused a lost Send back when it was asked again: it never arrived. The note is kept. */
    #[Locked]
    public bool $sendBackUndelivered = false;

    /** The red request already sent back from this page: Send back is not offered for it again. */
    #[Locked]
    public string $sentBackFrom = '';

    /**
     * The note of a Send back whose answer was lost, or null. Until the Director answers, the note cannot change, so
     * asking again repeats the same request under the same key and never starts a second job.
     */
    #[Locked]
    public ?string $sendBackPending = null;

    /** The red request that lost Send back was for: asking again goes to it, whatever the job names by then. */
    #[Locked]
    public string $sendBackPendingId = '';

    /** The job shown as sent back was made by an earlier press whose answer was lost, not by the last one. */
    #[Locked]
    public bool $sentBackEarlier = false;

    public function mount(string $job): void
    {
        $this->jobId = $job;
        $this->cancelKey = DirectorClient::newKey();
        $this->decisionKey = DirectorClient::newKey();
        $this->retryLandKey = DirectorClient::newKey();
        $this->sendBackKey = DirectorClient::newKey();
        $this->refetch();
        abort_if($this->refusedStatus === 404, 404);
    }

    public function refetch(): void
    {
        $job = $this->attempt(fn () => $this->director()->get('jobs/'.rawurlencode($this->jobId)));
        if (! is_array($job)) {
            return;
        }
        $this->hold('job', $this->jobId, (array) ($job['job'] ?? $job));
        $this->loadApprovals(['job' => $this->jobId]);
        $this->followLandRequest(true);

        $this->readIntent((string) (($job['job'] ?? $job)['intent_id'] ?? ''));
        $this->afterChanges();
    }

    /**
     * GET intents/{id}: the intent, every job on its lane ($attempts) and their runs.
     */
    private function readIntent(string $intentId): void
    {
        if ($intentId === '') {
            return;
        }
        $bundle = $this->attempt(fn () => $this->director()->get('intents/'.rawurlencode($intentId)));
        if (! is_array($bundle)) {
            return;
        }
        $this->hold('intent', $intentId, (array) $bundle['intent']);
        $attempts = ListRecords::lanes(array_values(array_filter((array) ($bundle['jobs'] ?? []), 'is_array')))[0]['attempts'] ?? [];
        $this->attempts = count($attempts) > 1
            ? array_map(fn (array $attempt): array => ['job_id' => (string) ($attempt['job_id'] ?? ''), 'state' => (string) ($attempt['state'] ?? '')], $attempts)
            : [];
        foreach ((array) ($bundle['runs'] ?? []) as $run) {
            $this->hold('run', (string) $run['run_id'], $run);
        }
    }

    protected function follows(array $change): bool
    {
        $record = (array) ($change['record'] ?? []);

        return match ($change['kind'] ?? null) {
            'job' => ($change['id'] ?? null) === $this->jobId,
            'intent' => ($change['id'] ?? null) === $this->intentId(),
            'run', 'decision' => ($record['job_id'] ?? null) === $this->jobId,
            'cancel' => ($record['job_id'] ?? null) === $this->jobId,
            default => false,
        };
    }

    protected function followsApproval(array $change): bool
    {
        return ($change['record']['job_id'] ?? null) === $this->jobId;
    }

    protected function afterChanges(): void
    {
        $job = $this->job();
        if ($job === null) {
            return;
        }

        $this->followLandRequest();

        $cancelId = $job['cancel']['cancel_id'] ?? null;
        $heldCancel = is_string($cancelId) ? $this->held('cancel', $cancelId) : null;
        if (is_string($cancelId) && ($heldCancel === null || ($heldCancel['state'] ?? null) !== ($job['cancel']['state'] ?? null))) {
            $cancel = $this->attempt(fn () => $this->director()->get('cancels/'.rawurlencode($cancelId)));
            if (is_array($cancel) && is_int($cancel['revision'] ?? null)) {
                $this->records = LiveUpdates::applyChange($this->records, ['kind' => 'cancel', 'id' => $cancelId,
                    'revision' => $cancel['revision'], 'record' => $cancel]) ?? $this->records;
            }
        }

        // Live text only for runs still in progress: a reported run shows its result instead.
        $live = array_values(array_filter((array) ($job['live_run_ids'] ?? []), fn (mixed $runId): bool => is_string($runId) && $this->held('run', $runId) === null));
        $this->output = array_intersect_key($this->output, array_flip($live));
        foreach ($live as $runId) {
            if (! isset($this->output[$runId])) {
                $this->catchUp($runId);
            }
        }

        $run = $this->primaryRun();
        if ($run === null) {
            return;
        }

        if ($this->evidenceRunId !== (string) $run['run_id']) {
            $this->evidenceRunId = (string) $run['run_id'];
            $this->receipt = [];
            $this->diff = null;
            $this->lastMessage = '';
            $this->transcriptRead = false;
        }

        $decisionId = $run['decision']['decision_id'] ?? null;
        if (is_string($decisionId) && ($this->receipt['decision_id'] ?? null) !== $decisionId) {
            $receipt = $this->attempt(fn () => $this->director()->find('runs/'.rawurlencode((string) $run['run_id']).'/decision'));
            if (is_array($receipt)) {
                $this->receipt = $receipt;
            }
        }

        $paths = array_column((array) ($run['files'] ?? []), 'path');
        if ($this->diff === null && in_array('evidence/candidate.diff', $paths, true)) {
            $bytes = $this->attempt(fn () => $this->evidence((string) $run['run_id'], 'evidence/candidate.diff'));
            if (is_string($bytes)) {
                $this->diff = RunEvidence::diffStat($bytes);
            }
        }
        if (! $this->transcriptRead && in_array('transcript.md', $paths, true)) {
            $bytes = $this->attempt(fn () => $this->evidence((string) $run['run_id'], 'transcript.md'));
            if (is_string($bytes)) {
                $this->lastMessage = RunEvidence::finalMessage($bytes);
                $this->transcriptRead = true;
            }
        }
    }

    protected function applyRunEvents(array $events): void
    {
        foreach ($events as $event) {
            if (($event['job_id'] ?? null) !== $this->jobId || ! is_string($event['run_id'] ?? null)) {
                continue;
            }
            $runId = $event['run_id'];
            if (! isset($this->output[$runId])) {
                $this->catchUp($runId);
            }
            if (isset($this->output[$runId])) {
                $this->output[$runId] = LiveUpdates::tail(LiveUpdates::appendOutput($this->output[$runId], [$event]));
            }
        }
    }

    public function requestCancel(): void
    {
        $this->validate(['cancelReason' => ['nullable', 'string', 'max:2000']]);

        try {
            $answer = $this->director()->write('jobs/'.rawurlencode($this->jobId).'/cancel', array_filter(['reason' => $this->cancelReason], fn (string $value): bool => $value !== ''), $this->cancelKey);
        } catch (DirectorUnavailable $unavailable) {
            $this->problem = __('The answer was lost: :why. Asking again is safe.', ['why' => $unavailable->getMessage()]);

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->is('idempotency_conflict')) {
                $this->cancelKey = DirectorClient::newKey();
            }
            $this->refetch();
            $this->problem = $refused->is('job_finished') ? __('The job is already over; there is nothing to cancel.') : $refused->explain();

            return;
        }

        $this->problem = '';
        $this->cancelKey = DirectorClient::newKey();
        $this->records = LiveUpdates::applyChange($this->records, ['kind' => 'cancel', 'id' => (string) $answer->body['cancel_id'],
            'revision' => (int) ($answer->body['revision'] ?? 0), 'record' => $answer->body]) ?? $this->records;
        $this->refetch();
    }

    /**
     * Ask to land this job (CLIENT-API.md "Request landing from a job"): no body, and asking again answers the same
     * request. The answer is the request's approval record; its status area follows it from here.
     */
    public function requestLand(): void
    {
        if (($this->job()['actions']['land'] ?? null) !== true) {
            return;
        }

        try {
            $answer = $this->director()->write('jobs/'.rawurlencode($this->jobId).'/land', [], DirectorClient::newKey());
        } catch (DirectorUnavailable|NotConnected $failure) {
            // This route takes no key: what there is now is the answer, so it is read, and never asked again for them.
            $read = $this->readLandAgain();
            if ($this->signedOut) {
                return;
            }
            $why = ['why' => rtrim($failure->getMessage(), '.')];
            $this->problem = $read
                ? __('The answer was lost: :why. The land may or may not have been asked for. This page shows what the Director has now; ask again only if no new land request shows.', $why)
                : __('The answer was lost: :why. The land may or may not have been asked for, and what the Director has now could not be read. Reload this page before asking again.', $why);

            return;
        } catch (DirectorRefused $refused) {
            $problem = $refused->explain();
            $this->refused($refused);
            $this->refetch();
            $this->problem = $problem;

            return;
        }

        $this->problem = '';
        if (is_string($answer->body['id'] ?? null)) {
            $this->approvals[$answer->body['id']] = [...$answer->body, 'kind' => 'land', 'job_id' => $this->jobId];
            $this->loadApproval($answer->body['id']);
        }
    }

    /**
     * The job, and the land request it names, read now. False when either could not be read: what is on the page may
     * then be from before.
     */
    private function readLandAgain(): bool
    {
        $job = $this->attempt(fn () => $this->director()->get('jobs/'.rawurlencode($this->jobId)));
        if (! is_array($job)) {
            return false;
        }
        $this->hold('job', $this->jobId, (array) ($job['job'] ?? $job));
        $id = $this->job()['land_request']['id'] ?? null;
        if (is_string($id)) {
            $request = $this->attempt(fn () => $this->director()->get('land-requests/'.rawurlencode($id)));
            if (! is_array($request)) {
                return false;
            }
            $this->approvals[$id] = [...$request, 'id' => $id, 'kind' => 'land', 'job_id' => $this->jobId];
        }
        $this->afterChanges();

        return true;
    }

    /**
     * The land request for this job, newest first: the job's `land_request` names it, or the one just requested.
     *
     * @return array<string, mixed>|null
     */
    public function landRequest(): ?array
    {
        $id = $this->job()['land_request']['id'] ?? null;
        if ($this->retriedTo !== '' && ($id === null || $id === $this->retriedFrom) && LandRequest::is($this->approvals[$this->retriedTo] ?? null)) {
            return $this->approvals[$this->retriedTo];
        }
        if (is_string($id) && LandRequest::is($this->approvals[$id] ?? null)) {
            return $this->approvals[$id];
        }
        foreach (array_reverse($this->approvals) as $approval) {
            if (LandRequest::is($approval) && ($approval['job_id'] ?? null) === $this->jobId) {
                return $approval;
            }
        }

        return null;
    }

    /**
     * Land the red request again (CLIENT-API.md "Request landing from a job"; `POST land-requests/{id}/retry`), only when
     * its `actions.retry` says so. The answer is a new request in `pinning`; the red one is kept, and the page follows
     * the new one as it follows a request just made with Land.
     */
    public function retryLand(): void
    {
        $red = $this->landRequest();
        if ($red === null || ! RecordActions::allows($red, 'retry')) {
            return;
        }
        $redId = (string) $red['id'];

        try {
            $answer = $this->director()->write('land-requests/'.rawurlencode($redId).'/retry', [], $this->retryLandKey);
        } catch (DirectorUnavailable|NotConnected $failure) {
            $this->problem = __('The answer was lost: :why. Asking again is safe.', ['why' => $failure->getMessage()]);

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->status >= 500) {
                // A 5xx may follow a recorded write (a proxy's 502): unknown, so the key stays.
                $this->problem = __('The answer was lost: :why. Asking again is safe.', ['why' => $refused->explain()]);

                return;
            }
            $this->landActionRefused($refused, $redId, 'retryLandKey');

            return;
        }

        $this->problem = '';
        $this->retryLandKey = DirectorClient::newKey();
        $newId = $answer->body['id'] ?? null;
        if (is_string($newId) && $newId !== '') {
            $this->approvals[$newId] = [...$answer->body, 'kind' => 'land', 'job_id' => $this->jobId];
            $this->retriedFrom = $redId;
            $this->retriedTo = $newId;
            $this->loadApproval($newId);
        }
    }

    /**
     * Whether Send back shows for this red request: its `actions.send_back`, and not already sent back from this page
     * nor waiting on another request's lost answer.
     *
     * @param  array<string, mixed>  $red
     */
    public function canSendBack(array $red): bool
    {
        $id = $red['id'] ?? null;

        return RecordActions::allows($red, 'send_back') && $id !== $this->sentBackFrom
            && ($this->sendBackPending === null || $id === $this->sendBackPendingId);
    }

    /**
     * Send the red land back to the agent as a new job on the same task and lane (`POST land-requests/{id}/send-back`),
     * only when its `actions.send_back` says so. The Director writes the red land, its failing rules and output tail
     * into the new job's note, then the owner's note (at most 4,000 bytes).
     *
     * While an earlier answer is lost, this repeats that same request byte for byte: its id, note and Idempotency-Key.
     * The Director looks the key up before it asks whether the lane moved on, so a recorded write answers with the job
     * it made. It is proof only when a red request answers 409 `conflict` or `intent_finished` that it never arrived;
     * every other refusal may come before the key is looked up and proves nothing. A newer job on the lane may be
     * anyone's. This one press goes out while `actions.send_back` is false, on purpose: the owner asked for it, the
     * page says it may send, and the Director alone decides. A read never sends it.
     */
    public function sendBackLand(): void
    {
        $asked = $this->sendBackPending;
        $red = $this->landRequest();
        if ($this->signedOut || ($asked === null && ($red === null || ! $this->canSendBack($red)))) {
            return;
        }
        if ($asked !== null && $this->sendBackNote !== $asked) {
            $this->sendBackNote = $asked;
            $this->problem = __('The earlier Send back may already have arrived, so its note is put back and stays as it was until the Director answers. Send back again to finish it; it will not start a second job.');

            return;
        }
        if (strlen($this->sendBackNote) > 4000) {
            $this->problem = __('The note is :bytes bytes; the Director takes at most 4,000. Shorten it; nothing was sent.', ['bytes' => number_format(strlen($this->sendBackNote))]);

            return;
        }
        $redId = $asked !== null ? $this->sendBackPendingId : (string) ($red['id'] ?? '');
        $note = $asked ?? $this->sendBackNote;
        $wasRed = false;

        try {
            $wasRed = $asked !== null && $this->readsRed($redId);
            $answer = $this->director()->write('land-requests/'.rawurlencode($redId).'/send-back',
                $note !== '' ? ['note' => $note] : [], $this->sendBackKey);
        } catch (DirectorUnavailable|NotConnected $failure) {
            $this->sendBackLost($redId, $failure->getMessage());

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->status >= 500) {
                $this->sendBackLost($redId, $refused->explain());
            } elseif ($asked !== null && $wasRed && $refused->status === 409 && in_array($refused->errorCode, ['conflict', 'intent_finished'], true)) {
                $this->sendBackPending = null;
                $this->sendBackPendingId = '';
                $this->sendBackKey = DirectorClient::newKey();
                $this->sendBackUndelivered = true;
                $this->problem = '';
                $this->loadApproval($redId);
            } else {
                // A lost one stays lost, with its note and key.
                $this->landActionRefused($refused, $redId, $asked === null ? 'sendBackKey' : null);
            }

            return;
        }

        $this->problem = '';
        $this->sendBackKey = DirectorClient::newKey();
        $this->sendBackNote = '';
        $this->sendBackPending = null;
        $this->sendBackPendingId = '';
        $this->sendBackUndelivered = false;
        $this->sentBackFrom = $redId;
        // The Director turns actions.send_back off once a newer job exists on the lane; read it again.
        $this->loadApproval($redId);
        $this->sentBackEarlier = $asked !== null && $answer->replayed;
        $job = $answer->body;
        if (is_string($job['job_id'] ?? null) && $job['job_id'] !== '') {
            $this->sentBackJobId = $job['job_id'];
        }
    }

    /**
     * Whether the Director says this request is red now. It answers a request that is not red with the same 409
     * before it looks the key up, so only then can a 409 mean a lost Send back never arrived.
     */
    private function readsRed(string $id): bool
    {
        try {
            return LandRequest::stage($this->director()->find('land-requests/'.rawurlencode($id)) ?? []) === 'red';
        } catch (DirectorRefused $refused) {
            if ($refused->status === 401) {
                throw $refused;
            }

            return false;
        }
    }

    /**
     * No answer, or a 5xx (which may follow a recorded write): the Send back may have arrived. Keep its id, note and key.
     */
    private function sendBackLost(string $redId, string $why): void
    {
        $this->sendBackPending = $this->sendBackNote;
        $this->sendBackPendingId = $redId;
        $this->problem = __('The answer was lost: :why. Sending back again with the same note is safe.', ['why' => $why]);
    }

    /**
     * A refused Retry or Send back: show the Director's words (a 409 says the lane moved or the request is no longer
     * red), read the request again, and take a fresh key when the old one was recorded for another body.
     */
    private function landActionRefused(DirectorRefused $refused, string $redId, ?string $keyProperty): void
    {
        $problem = $refused->explain();
        if ($keyProperty !== null && $refused->is('idempotency_conflict')) {
            $this->{$keyProperty} = DirectorClient::newKey();
        }
        $this->refused($refused);
        if ($refused->status !== 401) {
            $this->loadApproval($redId);
            $this->problem = $problem;
        }
    }

    /**
     * Read the job's land request when the job names one this page does not hold at that stage and revision. A page
     * load reads it this way and never POSTs to find one.
     */
    private function followLandRequest(bool $always = false): void
    {
        $named = $this->job()['land_request'] ?? null;
        if (! is_array($named) || ! is_string($named['id'] ?? null)) {
            return;
        }
        $held = $this->approvals[$named['id']] ?? null;
        if (! $always && is_array($held) && LandRequest::stage($held) === ($named['stage'] ?? null) && ($held['revision'] ?? null) === ($named['revision'] ?? null)
            && ($held['progress'] ?? null) == ($named['progress'] ?? null)) {
            return;
        }
        // Held as a job-linked land so loadApproval reads it from land-requests/{id}.
        $this->approvals[$named['id']] = [...(is_array($held) ? $held : []), 'id' => $named['id'], 'kind' => 'land', 'job_id' => $this->jobId];
        $this->loadApproval($named['id']);
        if (! isset($this->approvals[$named['id']]['status']) && ! isset($this->approvals[$named['id']]['stage'])) {
            // Not readable (yet): hold nothing rather than an empty request.
            unset($this->approvals[$named['id']]);
        }
    }

    /**
     * The status area's poll while the request is still moving (wire:poll, as the conversation page polls turns). After
     * an expiry while landing it reads the job too: no job change marks the end of the Director's late-outcome window,
     * so `actions.land` turning true again is only seen by reading it.
     */
    public function refreshLandRequest(): void
    {
        $request = $this->landRequest();
        if ($request === null || ! $this->landRequestMoving($request)) {
            return;
        }
        if (LandRequest::expiredWhileLanding($request)) {
            $job = $this->attempt(fn () => $this->director()->get('jobs/'.rawurlencode($this->jobId)));
            if (is_array($job)) {
                $this->hold('job', $this->jobId, (array) ($job['job'] ?? $job));
            }
        }
        $this->loadApproval((string) $request['id']);
    }

    /**
     * Whether the land request can still change: until its stage is final; after an expiry while landing, until the
     * Director gives an outcome (the request leaves `expired`) or ends the wait (the job's `actions.land` is true),
     * with a safety cap in case neither comes.
     *
     * @param  array<string, mixed>  $request
     */
    public function landRequestMoving(array $request): bool
    {
        if (! LandRequest::terminal($request)) {
            return true;
        }
        if (! LandRequest::expiredWhileLanding($request) || RecordActions::allows($this->job() ?? [], 'land')) {
            return false;
        }
        $this->lateOutcomeSince ??= now()->getTimestamp();

        return now()->getTimestamp() - $this->lateOutcomeSince < LandRequest::LateOutcomeSafetyCap;
    }

    public function approve(): void
    {
        $this->decide('approve');
    }

    public function reject(): void
    {
        $this->decide('reject');
    }

    private function decide(string $decision): void
    {
        $run = $this->primaryRun();
        abort_if($run === null, 404);

        $this->validate(['decisionNote' => ['nullable', 'string', 'max:4000']]);
        $runId = (string) $run['run_id'];

        try {
            $answer = $this->director()->write('runs/'.rawurlencode($runId).'/decision',
                array_filter(['decision' => $decision, 'note' => $this->decisionNote], fn (string $value): bool => $value !== ''), $this->decisionKey);
        } catch (DirectorUnavailable $unavailable) {
            $this->problem = __('The answer was lost: :why. Deciding again is safe.', ['why' => $unavailable->getMessage()]);

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->is('already_decided') && is_array($refused->body['decision'] ?? null)) {
                $this->receipt = $refused->body['decision'];
                $this->refetch();

                return;
            }
            if ($refused->is('idempotency_conflict')) {
                $this->decisionKey = DirectorClient::newKey();
            }
            $this->problem = $refused->explain();

            return;
        }

        $this->problem = '';
        $this->receipt = $answer->body;
        $this->decisionKey = DirectorClient::newKey();
        $this->refetch();
    }

    /**
     * @return array<string, mixed>|null
     */
    public function job(): ?array
    {
        return $this->held('job', $this->jobId);
    }

    /**
     * @return array<string, mixed>|null
     */
    public function intent(): ?array
    {
        $id = $this->intentId();

        return $id !== '' ? $this->held('intent', $id) : null;
    }

    public function intentId(): string
    {
        return (string) ($this->job()['intent_id'] ?? '');
    }

    /**
     * @return array<string, mixed>
     */
    public function meta(): array
    {
        return (array) ($this->intent()['meta'] ?? []);
    }

    /**
     * Which model the coding job runs on and, when `start_task model: "auto"` chose it, why: the job's
     * `meta.route` (`{model, reason, languages}`), falling back to the intent's `meta.model`.
     *
     * @return array{model: string, reason: string}
     */
    public function route(): array
    {
        $route = $this->job()['meta']['route'] ?? null;
        $route = is_array($route) ? $route : [];
        $model = is_string($route['model'] ?? null) && $route['model'] !== '' ? $route['model'] : ($this->meta()['model'] ?? '');

        return [
            'model' => is_string($model) ? $model : '',
            'reason' => is_string($route['reason'] ?? null) ? $route['reason'] : '',
        ];
    }

    /**
     * What happened when this lane was landed (CLIENT-API.md §6.4), or null before anyone landed it.
     *
     * @return array<string, mixed>|null
     */
    public function landRecord(): ?array
    {
        $land = $this->job()['land'] ?? null;

        return is_array($land) ? $land : null;
    }

    /**
     * The branch the lane landed on. Records written by early `cs land` builds hold the checkout's folder path in
     * `main`; a branch name never starts with a slash, so those show as the folder's name.
     */
    public function landedBranch(): string
    {
        $main = (string) ($this->landRecord()['main'] ?? '');

        return match (true) {
            $main === '' => 'main',
            str_starts_with($main, '/') => basename($main),
            default => $main,
        };
    }

    public function landed(): bool
    {
        return ($this->landRecord()['state'] ?? null) === 'landed';
    }

    /**
     * @return array<string, mixed>|null
     */
    public function primaryRun(): ?array
    {
        $job = $this->job();
        if ($job === null) {
            return null;
        }
        $runId = $job['run_id'] ?? null;
        if (is_string($runId)) {
            return $this->held('run', $runId);
        }
        $runIds = array_values(array_filter((array) ($job['run_ids'] ?? []), 'is_string'));
        $last = $runIds !== [] ? $runIds[array_key_last($runIds)] : null;

        return is_string($last) ? $this->held('run', $last) : null;
    }

    /**
     * A run's evidence file, or null when the Director does not give it (a refusal is not the file's contents).
     */
    private function evidence(string $runId, string $path): ?string
    {
        $response = $this->director()->file('runs', $runId, $path);

        return $response->successful() ? $response->body() : null;
    }

    private function catchUp(string $runId): void
    {
        $caught = LiveUpdates::catchUp($this->output[$runId] ?? null, fn (int $after): mixed => $this->attempt(fn () => $this->director()->get('runs/'.rawurlencode($runId).'/events', ['after' => $after])), LiveUpdates::OUTPUT_TAIL);
        if ($caught !== null) {
            $this->output[$runId] = $caught;
        }
    }
};
?>

<section class="mx-auto flex w-full max-w-6xl flex-col gap-6" data-test="lane-page"
         x-data="directorStream(@js(route('stream')))">
    @php($job = $this->job())
    @php($intent = $this->intent())
    @php($run = $this->primaryRun())
    @php($meta = $this->meta())

    <x-client.page-header :back="route('lanes.index')" :back-label="__('Task lanes')">
        <span data-test="lane-title">{{ $job && $intent ? (filled($intent['title'] ?? null) ? $intent['title'] : $intent['task']) : __('Task lane') }}</span>
        <x-slot:status>
            @if ($job)
                <x-client.job-state :job="$job" />
                <x-client.land-state :land="$this->landRecord()" />
            @endif
        </x-slot:status>
        <x-slot:actions>
            <x-client.stream-dot />
        </x-slot:actions>
    </x-client.page-header>

    @if ($problem !== '')
        <flux:callout variant="danger" icon="exclamation-triangle" data-test="problem">
            <flux:callout.text>{{ $problem }}</flux:callout.text>
        </flux:callout>
    @endif

    {{-- A lost Send back, whatever else the page can still show: its request may be gone, or the credential refused. --}}
    @php($red = $this->landRequest())
    @php($landShown = $job && $intent && $red !== null)
    @if ($sendBackPending !== null && ($signedOut || ! $landShown || ! $this->canSendBack($red)))
        <div class="space-y-1" data-test="send-back-unknown">
            <p class="text-sm">{{ $signedOut
                ? __('You were signed out before the Director answered your Send back, so it may or may not have arrived. It can\'t be checked from here.')
                : __('The answer to your Send back was lost, and this failed land does not offer Send back now. Check whether it arrived: if it did, you get its job. If it did not and can still be sent, this sends it. It never starts a second job.') }}</p>
            @if ($sendBackPending !== '')
                <p class="text-xs text-zinc-500">{{ __('Your note, kept here') }}:</p>
                <pre class="whitespace-pre-wrap break-words rounded-md bg-zinc-50 p-2 text-xs dark:bg-white/5" data-test="send-back-kept-note">{{ $sendBackPending }}</pre>
            @endif
            @unless ($signedOut)
                <flux:button size="sm" wire:click="sendBackLand" data-test="check-send-back">{{ __('Check whether it arrived') }}</flux:button>
            @endunless
        </div>
    @elseif (! $signedOut && ! $landShown && $sentBackJobId !== '')
        <p class="text-sm" data-test="sent-back">
            {{ $sentBackEarlier ? __('Your earlier Send back had arrived, as job') : __('Sent back as a new job') }}:
            <flux:link :href="route('lanes.show', $sentBackJobId)" wire:navigate class="font-mono text-xs" data-test="sent-back-job">{{ $sentBackJobId }}</flux:link>
        </p>
    @elseif (($signedOut || (! $landShown && $sendBackUndelivered)) && $sendBackNote !== '')
        <div class="space-y-1">
            @if (! $signedOut)
                <p class="text-sm" data-test="send-back-undelivered">{{ __('This failed land can no longer be sent back. The Director has no record of your Send back.') }}</p>
            @endif
            <p class="text-xs text-zinc-500">{{ __('Your note, kept here') }}:</p>
            <pre class="whitespace-pre-wrap break-words rounded-md bg-zinc-50 p-2 text-xs dark:bg-white/5" data-test="send-back-kept-note">{{ $sendBackNote }}</pre>
        </div>
    @endif

    @if ($job && $intent)
        @php($landRecord = $this->landRecord())
        @php($landRequest = $this->landRequest())
        @php($landRequestId = $landRequest['id'] ?? null)

        <div class="grid gap-x-10 gap-y-6 lg:grid-cols-[minmax(0,1fr)_19rem]">
            <div class="min-w-0 space-y-6">
                {{-- What waits on you comes first: a request beyond the sandbox, the decision, then landing. --}}
                @foreach ($this->approvalsWaiting() as $approval)
                    @continue(($approval['id'] ?? null) === $landRequestId)
                    <x-client.action-approval :approval="$approval" :show-job="false" />
                @endforeach

                {{-- A land requested from this job: where it is, and the pin to confirm while it waits on the owner. --}}
                @if ($landRequest !== null)
                    @php($landMoving = $this->landRequestMoving($landRequest))
                    <div @if ($landMoving) wire:poll.5s="refreshLandRequest" @endif data-test="lane-land-request">
                        <x-client.section :heading="__('Land on main')">
                            @if ($landMoving && \App\Client\LandRequest::expiredWhileLanding($landRequest))
                                <p class="text-sm text-amber-700 dark:text-amber-400" data-test="land-late-outcome">{{ __('Expired while landing. Waiting to hear whether it finished…') }}</p>
                            @endif
                            <x-client.action-approval :approval="$landRequest" :show-job="false" />
                            {{-- A red land: the Director alone says whether it can be retried or sent back (`actions`). --}}
                            @if (\App\Client\LandRequest::stage($landRequest) === 'red')
                                @allowed($landRequest, 'retry')
                                <div class="flex flex-wrap items-center gap-2" data-test="land-red-retry">
                                    <flux:button size="sm" variant="primary" icon="arrow-path" wire:click="retryLand" data-test="retry-land">{{ __('Retry the land') }}</flux:button>
                                    <span class="text-xs text-zinc-500">{{ __('Pins the lane again and runs the land check on the new pin; this red request is kept.') }}</span>
                                </div>
                                @endallowed
                                @if ($this->canSendBack($landRequest))
                                <form wire:submit="sendBackLand" class="space-y-2" data-test="land-red-send-back">
                                    <flux:textarea wire:model="sendBackNote" :disabled="$sendBackPending !== null" :aria-label="__('Note for the agent (optional)')" :placeholder="__('Note for the agent (optional, at most 4,000 bytes)')" rows="2" resize="vertical" data-test="send-back-note" />
                                    <div class="flex flex-wrap items-center gap-2">
                                        <flux:button size="sm" type="submit" icon="arrow-uturn-left" data-test="send-back">{{ __('Send back') }}</flux:button>
                                        <span class="text-xs text-zinc-500">{{ __('Starts a new job on this lane; its note carries the failing rules and the output tail.') }}</span>
                                    </div>
                                </form>
                                @endif
                            @endif
                            @if ($sendBackPending === null && $sentBackJobId !== '')
                                <p class="text-sm" data-test="sent-back">
                                    {{ $sentBackEarlier ? __('Your earlier Send back had arrived, as job') : __('Sent back as a new job') }}:
                                    <flux:link :href="route('lanes.show', $sentBackJobId)" wire:navigate class="font-mono text-xs" data-test="sent-back-job">{{ $sentBackJobId }}</flux:link>
                                </p>
                            @elseif ($sendBackPending === null && $sendBackUndelivered && ! $this->canSendBack($landRequest))
                                <div class="space-y-1" data-test="send-back-undelivered">
                                    <p class="text-sm">{{ __('This failed land can no longer be sent back. The Director has no record of your Send back.') }}</p>
                                    @if ($sendBackNote !== '')
                                        <p class="text-xs text-zinc-500">{{ __('Your note, kept here') }}:</p>
                                        <pre class="whitespace-pre-wrap break-words rounded-md bg-zinc-50 p-2 text-xs dark:bg-white/5" data-test="send-back-kept-note">{{ $sendBackNote }}</pre>
                                    @endif
                                </div>
                            @endif
                        </x-client.section>
                    </div>
                @endif

                @if ($run && ($receipt !== [] || ! $this->landed()))
                    @if ($receipt !== [])
                        <div class="flex items-center gap-2 text-sm" data-test="lane-decision">
                            <span class="text-zinc-500">{{ __('Approve or reject') }}:</span>
                            <flux:badge size="sm" :color="$receipt['decision'] === 'approve' ? 'green' : 'red'" data-test="decision-receipt">{{ $receipt['decision'] }}</flux:badge>
                        </div>
                    @else
                        <x-client.needs-action :heading="__('Approve or reject')" data-test="lane-decision">
                            <flux:textarea wire:model="decisionNote" :aria-label="__('Note on the decision (optional)')" :placeholder="__('Note (optional)')" rows="1" resize="vertical" />
                            @allowed($run, 'decide')
                            <div class="flex gap-2">
                                <flux:button size="sm" variant="primary" icon="check" wire:click="approve">{{ __('Approve') }}</flux:button>
                                <flux:button size="sm" variant="danger" icon="x-mark" wire:click="reject">{{ __('Reject') }}</flux:button>
                            </div>
                            @endallowed
                        </x-client.needs-action>
                    @endif
                @endif

                {{-- A `cs land` from the command line that failed or was refused: read-only, no action. A job with a land
                     request shows that request's status instead. --}}
                @if (in_array($landRecord['state'] ?? null, ['failed', 'refused'], true) && $landRequest === null && ($job['land_request'] ?? null) === null)
                    <flux:callout :variant="$landRecord['state'] === 'refused' ? 'warning' : 'danger'" icon="exclamation-triangle" data-test="land-problem" data-state="{{ $landRecord['state'] }}">
                        <flux:callout.heading>{{ $landRecord['state'] === 'refused' ? __('Landing was refused') : __('Landing failed') }}</flux:callout.heading>
                        <flux:callout.text>{{ filled($landRecord['reason'] ?? null) && is_string($landRecord['reason']) ? $landRecord['reason'] : __('No reason was recorded.') }}</flux:callout.text>
                    </flux:callout>
                @endif

                @if ($this->landed())
                    <x-client.section data-test="lane-landed">
                        <div class="flex flex-wrap items-center gap-2">
                            <flux:icon.check-circle variant="mini" class="text-emerald-500" />
                            <h2 class="text-sm font-medium">{{ __('Landed on :main', ['main' => $this->landedBranch()]) }}</h2>
                        </div>
                        <p class="text-sm text-zinc-500">
                            {{ __('Commit') }}: <span class="font-mono text-zinc-800 dark:text-zinc-200" data-test="land-commit">{{ $landRecord['commit'] ?? '—' }}</span>
                            · {{ __('By') }}: {{ $landRecord['landed_by'] ?? '—' }}
                            · {{ __('At') }}: <x-client.time :at="$landRecord['landed_at'] ?? null" :fallback="'—'" />
                        </p>
                    </x-client.section>
                @endif

                @php($otherApprovals = array_values(array_filter($this->approvals, fn (array $approval): bool => ! \App\Livewire\ApprovalsPage::waits($approval) && ! in_array($approval['id'] ?? null, [$landRequestId, $retriedFrom], true))))
                @if ($otherApprovals !== [])
                    <x-client.section :heading="__('Requests beyond the sandbox')" data-test="lane-approvals">
                        <div class="space-y-3">
                            @foreach ($otherApprovals as $approval)
                                <x-client.action-approval :approval="$approval" :show-job="false" />
                            @endforeach
                        </div>
                    </x-client.section>
                @endif

                @foreach ((array) ($job['live_run_ids'] ?? []) as $runId)
                    @php($reported = $this->held('run', $runId))
                    <x-client.section :heading="__('Live output')" wire:key="live-{{ $runId }}" data-test="live-output" data-run="{{ $runId }}">
                        @if ($reported)
                            <p class="text-sm" data-test="live-replaced">{{ __('The run finished; the result is below.') }}</p>
                        @else
                            <pre class="max-h-[28rem] overflow-auto whitespace-pre-wrap rounded-xl bg-black/[.04] p-3 font-mono text-[13px] leading-5 dark:bg-white/[.05]" data-test="live-text">{{ $output[$runId]['text'] ?? '' }}</pre>
                        @endif
                    </x-client.section>
                @endforeach

                @if ($run)
                    <div class="space-y-6" data-test="lane-result">
                        @if ($lastMessage !== '')
                            <x-client.section :heading="__('The agent\'s last message')" data-test="last-message">
                                <x-client.markdown :text="$lastMessage" class="!text-[15px] !leading-7" />
                            </x-client.section>
                        @endif

                        @if ($diff !== null)
                            <x-client.section :heading="trans_choice(':count file touched|:count files touched', count($diff['files'])).' · '.__('+:added / -:removed lines', ['added' => $diff['added'], 'removed' => $diff['removed']])" data-test="diff-stat">
                                @if ($diff['files'] !== [])
                                    <ul class="divide-y divide-black/5 rounded-xl border border-black/[.08] font-mono text-[13px] dark:divide-white/5 dark:border-white/[.08]">
                                        @foreach ($diff['files'] as $path)
                                            <li class="truncate px-3 py-1.5" wire:key="file-{{ $path }}">{{ $path }}</li>
                                        @endforeach
                                    </ul>
                                @endif
                            </x-client.section>
                        @endif
                    </div>
                @endif
            </div>

            <aside class="space-y-6 lg:border-s lg:border-black/[.06] lg:ps-6 lg:dark:border-white/[.06]" data-test="lane-state">
                <x-client.facts>
                    @php($route = $this->route())
                    <x-client.fact :label="__('Model')" mono>{{ $route['model'] !== '' ? $route['model'] : '—' }}</x-client.fact>
                    @if ($route['reason'] !== '')
                        <x-client.fact :label="__('Model routing')" data-test="model-routing">{{ $route['reason'] }}</x-client.fact>
                    @endif
                    <x-client.fact :label="__('Machine')" mono>{{ $job['node'] }}</x-client.fact>
                    @if (filled($meta['repo'] ?? null))
                        <x-client.fact :label="__('Lane')" mono title="{{ $meta['repo'] }}/{{ $meta['lane'] }}">{{ $meta['repo'] }}/{{ $meta['lane'] }}</x-client.fact>
                    @else
                        <x-client.fact :label="__('Where')">{{ __('scratch workspace') }}</x-client.fact>
                    @endif
                    @if ($run)
                        <x-client.fact :label="__('Check verdict')" data-test="verdict"><strong>{{ $run['verdict'] ?? '—' }}</strong></x-client.fact>
                        <x-client.fact :label="__('Run')" mono title="{{ $run['run_id'] }}"><flux:link :href="route('runs.show', $run['run_id'])" wire:navigate>{{ $run['run_id'] }}</flux:link></x-client.fact>
                    @endif
                    <x-client.fact :label="__('Started')" data-test="lane-times"><x-client.time :at="$job['created_at'] ?? null" :fallback="'—'" /></x-client.fact>
                    @if (filled($job['finished_at'] ?? null))
                        <x-client.fact :label="__('Finished')"><x-client.time :at="$job['finished_at']" /></x-client.fact>
                    @endif
                    <x-client.fact :label="__('Task lane')" mono title="{{ $job['job_id'] }}">{{ $job['job_id'] }}</x-client.fact>
                    @if ($attempts !== [])
                        <x-client.fact :label="__('Attempts')" data-test="lane-attempts">
                            @foreach ($attempts as $number => $attempt)
                                <span class="whitespace-nowrap" wire:key="attempt-{{ $attempt['job_id'] }}">
                                    @if ($attempt['job_id'] === $jobId)
                                        <strong data-test="this-attempt">#{{ $number + 1 }} {{ $attempt['state'] }}</strong>
                                    @else
                                        <flux:link :href="route('lanes.show', $attempt['job_id'])" wire:navigate>#{{ $number + 1 }} {{ $attempt['state'] }}</flux:link>
                                    @endif
                                </span>@if (! $loop->last)<span class="text-zinc-400"> · </span>@endif
                            @endforeach
                        </x-client.fact>
                    @endif
                </x-client.facts>

                {{-- The Director alone says whether landing can be asked for now (`actions.land`); without it, no button. --}}
                @if (($job['actions']['land'] ?? null) === true)
                    <flux:button size="sm" variant="primary" icon="arrow-up-on-square" wire:click="requestLand" data-test="request-land">{{ __('Land') }}</flux:button>
                @endif

                @php($cancelId = $job['cancel']['cancel_id'] ?? null)
                @if (is_string($cancelId))
                    @php($cancel = $this->held('cancel', $cancelId) ?? $job['cancel'])
                    <p class="text-sm" data-test="cancel" data-state="{{ $cancel['state'] }}">{{ __('Cancel') }}: {{ $cancel['state'] }}</p>
                @elseif (! in_array($job['state'], ['done', 'error'], true))
                    @allowed($job, 'cancel')
                    <form wire:submit="requestCancel" class="space-y-2">
                        <flux:input size="sm" wire:model="cancelReason" :aria-label="__('Reason for cancelling (optional)')" :placeholder="__('Reason (optional)')" />
                        <flux:button size="sm" type="submit" variant="danger" icon="stop">{{ __('Cancel') }}</flux:button>
                    </form>
                    @endallowed
                @endif
            </aside>
        </div>
    @endif
</section>
