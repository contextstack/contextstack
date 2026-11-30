<?php

namespace App\NativeComponents;

use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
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
 * the screen's own refresh; an owner confirms the pin from Waiting. Each action keeps one Idempotency-Key until it is
 * recorded.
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

    public string $cancelKey = '';

    public string $decisionKey = '';

    public bool $loaded = false;

    public function mount(): void
    {
        $this->jobId = Json::string($this->param('id'));
        $this->cancelKey = DirectorClient::newKey();
        $this->decisionKey = DirectorClient::newKey();
        $this->refresh();
    }

    public function onResume(): void
    {
        $this->refresh();
    }

    /**
     * There is no event stream on the phone yet, so the open lane checks again every 10 seconds.
     */
    #[Poll(10000)]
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
        if ($id === '') {
            $this->landRequest = [];

            return;
        }
        if (Json::string($this->landRequest['id'] ?? null) === $id && LandRequests::finished($this->landRequest) && ! $this->awaitingLateOutcome()) {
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
        } catch (DirectorUnavailable) {
            $this->problem = 'The Director could not be reached, so the land request may not have arrived. Asking again is safe.';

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
        } catch (DirectorUnavailable) {
            $this->problem = 'The Director could not be reached, so the cancel may not have arrived. Asking again is safe.';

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
        } catch (DirectorUnavailable) {
            $this->problem = 'The Director could not be reached, so the decision may not have arrived. Deciding again is safe.';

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
