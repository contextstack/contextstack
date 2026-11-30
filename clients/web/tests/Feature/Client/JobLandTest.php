<?php

use App\Client\LandRequest;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;

beforeEach(fn () => connectClientWeb());

/**
 * A finished lane job (LanePagesTest's records) with what the Director says about landing it.
 *
 * @return array<string, mixed>
 */
function landableJob(array $over = []): array
{
    return [...['job_id' => 'job_lane', 'intent_id' => 'int_lane', 'node' => 'laptop', 'created_at' => '2026-11-29T09:00:05Z', 'live_run_ids' => [], 'revision' => 2],
        ...['state' => 'done', 'run_id' => 'run_lane', 'run_ids' => ['run_lane'], 'land' => null, 'land_request' => null,
            'actions' => ['cancel' => false, 'land' => true], ...$over]];
}

/**
 * A land request made from job_lane (CLIENT-API.md "Request landing from a job"), pinned and waiting on the owner.
 *
 * @return array<string, mixed>
 */
function jobLandRequest(array $over = []): array
{
    return [...['id' => 'act_land', 'kind' => 'land', 'conversation_id' => null, 'job_id' => 'job_lane', 'repo' => 'contextstack', 'lane' => 'ui-lanes',
        'status' => 'needs_owner', 'stage' => 'waiting_on_owner', 'revision' => 42, 'created_at' => '2026-11-29T10:00:00Z',
        'commit' => str_repeat('c0ffee12', 5), 'base' => str_repeat('ba5e0000', 5), 'diff_stat' => '1 file changed, 2 insertions(+)',
        'protected' => false, 'tracing' => true, 'land_check' => 'host', 'reason' => null, 'outcome' => null,
        'actions' => ['decide' => true, 'answer' => true]], ...$over];
}

/**
 * The fake Director for job_lane's page; $more wins over the defaults.
 *
 * @param  array<string, mixed>  $job
 * @param  list<array<string, mixed>>  $approvals  what `GET action-approvals?job=job_lane` lists
 * @param  array<string, mixed>  $more
 */
function fakeLandableLane(array $job, array $approvals = [], array $more = []): void
{
    $run = ['run_id' => 'run_lane', 'job_id' => 'job_lane', 'intent_id' => 'int_lane', 'node' => 'laptop', 'received_at' => '2026-11-29T09:50:00Z',
        'verdict' => 'pass', 'files' => [], 'decision' => null, 'land' => null, 'revision' => 9];
    Http::fake([
        ...$more,
        director('jobs/job_lane') => Http::response($job),
        director('intents/int_lane') => Http::response(['intent' => ['intent_id' => 'int_lane', 'title' => 'Fix the widget', 'node' => 'laptop', 'spec' => 'spec.yaml',
            'task' => 'tasks/ui-lanes', 'trials' => 1, 'meta' => ['repo' => 'contextstack', 'lane' => 'ui-lanes', 'model' => 'codex'], 'lane' => true,
            'created_at' => '2026-11-29T09:00:00Z', 'revision' => 1], 'jobs' => [$job], 'runs' => [$run]]),
        director('action-approvals?job=job_lane') => Http::response(['action_approvals' => $approvals]),
    ]);
    fakeDirectorBackground();
}

it('shows Land only when the job\'s actions.land is true', function (?array $actions, bool $shown) {
    meOnDirector(meAs('owner'));
    $job = landableJob();
    if ($actions === null) {
        unset($job['actions']);
    } else {
        $job['actions'] = $actions;
    }
    fakeLandableLane($job);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane']);
    $shown ? $page->assertSeeHtml('data-test="request-land"') : $page->assertDontSeeHtml('data-test="request-land"');
})->with([
    'land true' => [['land' => true], true],
    'land false' => [['land' => false, 'cancel' => true], false],
    'no actions (older Director)' => [null, false],
]);

it('requests the land with no body and then shows the request\'s stage', function () {
    meOnDirector(meAs('owner'));
    $pending = jobLandRequest(['status' => 'pending', 'stage' => 'pinning', 'revision' => 40, 'commit' => null, 'base' => null, 'diff_stat' => null,
        'protected' => null, 'tracing' => null, 'land_check' => null]);
    fakeLandableLane(landableJob(), more: [
        director('jobs/job_lane/land') => Http::response($pending),
        director('land-requests/act_land') => Http::response($pending),
    ]);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertDontSeeHtml('data-test="land-request-status"')
        ->call('requestLand')
        ->assertSet('problem', '')
        ->assertSeeHtml('data-stage="pinning"')
        ->assertSeeHtml('wire:poll.5s="refreshLandRequest"')
        ->assertSee('Its machine pins the commit')
        ->assertDontSeeHtml('data-test="approve-action"');

    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === director('jobs/job_lane/land')
        && $request->data() === []);
    Http::assertSent(fn (Request $request) => $request->method() === 'GET' && $request->url() === director('land-requests/act_land'));
});

it('shows the Director\'s refusal of a land request', function () {
    meOnDirector(meAs('member'));
    fakeLandableLane(landableJob(), more: [
        director('jobs/job_lane/land') => Http::response(['error' => 'Conflict', 'code' => 'not_landable', 'detail' => 'the job has no writable lane'], 409),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->call('requestLand')
        ->assertSee('the job has no writable lane');
});

it('reads the job\'s land request on load without asking to land, and shows the pin to its owner', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'waiting_on_owner', 'revision' => 42]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest()),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-stage="waiting_on_owner"')
        ->assertSeeHtml('data-commit="'.str_repeat('c0ffee12', 5).'"')
        ->assertSee(substr(str_repeat('c0ffee12', 5), 0, 12))
        ->assertSee(str_repeat('ba5e0000', 5))
        ->assertSeeHtml('data-test="land-diff-stat">1 file changed, 2 insertions(+)')
        ->assertSeeInOrder(['Protected paths changed', 'no', 'Changes tracing/', 'yes'])
        ->assertSee('This check runs on your Mac with your full permissions (host mode).')
        ->assertSeeHtml('data-test="approve-action"')
        ->assertSeeHtml('data-test="deny-action"');

    Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
});

it('shows the land request\'s status, not the failed command-line land, when the job has a land request', function () {
    meOnDirector(meAs('owner'));
    $land = ['land_id' => 'lnd_1', 'state' => 'failed', 'repo' => 'contextstack', 'lane' => 'ui-lanes', 'main' => 'main', 'commit' => null,
        'reason' => 'check failed: harness line cap', 'landed_by' => 'owner', 'landed_at' => '2026-11-29T09:55:00Z'];
    fakeLandableLane(landableJob(['land' => $land, 'land_request' => ['id' => 'act_land', 'stage' => 'waiting_on_owner', 'revision' => 42]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest()),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-test="lane-land-request"')
        ->assertSeeHtml('data-stage="waiting_on_owner"')
        ->assertDontSeeHtml('data-test="land-problem"')
        ->assertDontSeeText('check failed: harness line cap');
});

it('shows no host line for a sandbox check, and no confirm when actions.decide is false', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'waiting_on_owner', 'revision' => 42]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['land_check' => 'sandbox', 'actions' => ['decide' => false, 'answer' => false]])),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertDontSeeHtml('data-test="land-host-mode"')
        ->assertDontSeeHtml('data-test="approve-action"')
        ->assertSeeHtml('data-test="approval-read-only"');
});

it('confirms the pin with its revision, and denies', function (string $decision) {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'waiting_on_owner', 'revision' => 42]]), more: [
        director('action-approvals/act_land/decide') => Http::response(jobLandRequest(['status' => 'approved', 'stage' => 'approved', 'revision' => 43])),
        director('land-requests/act_land') => Http::response(jobLandRequest()),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->call('decideApproval', 'act_land', $decision)
        ->assertSet('problem', '');

    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === director('action-approvals/act_land/decide')
        && $request->data() === ['decision' => $decision, 'revision' => 42] && $request->hasHeader('Idempotency-Key'));
})->with(['approve', 'deny']);

it('says the lane changed on a 409, reads the new pin, and does not retry', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'waiting_on_owner', 'revision' => 42]]), more: [
        director('action-approvals/act_land/decide') => Http::response(['error' => 'Conflict', 'code' => 'conflict', 'detail' => 'stale revision'], 409),
        director('land-requests/act_land') => Http::sequence()
            ->push(jobLandRequest())
            ->push(jobLandRequest(['revision' => 44, 'commit' => str_repeat('9e', 20)])),
    ]);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->call('decideApproval', 'act_land', 'approve')
        ->assertSet('problem', 'The lane changed since this was pinned; review the new pin.')
        ->assertSeeHtml('data-commit="'.str_repeat('9e', 20).'"');

    expect($page->get('approvals')['act_land']['revision'])->toBe(44);
    expect(collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->url() === director('action-approvals/act_land/decide'))->count())->toBe(1);
});

it('shows the landed sha, the red reason, and an unknown stage as its word', function (array $over, string $stage, string $text) {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => $stage, 'revision' => 50]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['revision' => 50, 'stage' => $stage, ...$over])),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-stage="'.$stage.'"')
        ->assertSee($text)
        ->assertDontSeeHtml('wire:poll.5s="refreshLandRequest"')
        ->assertDontSeeHtml('data-test="approve-action"');
})->with([
    'landed, sha from the last attempt' => [['status' => 'approved', 'outcome' => ['attempts' => [
        ['state' => 'failed', 'reason' => 'gate red', 'land_id' => 'lnd_1', 'time' => '2026-11-29T10:10:00Z'],
        ['state' => 'landed', 'reason' => null, 'land_id' => 'lnd_2', 'time' => '2026-11-29T10:20:00Z', 'commit' => 'feedface00112233'],
    ]]], 'landed', 'feedface00112233'],
    'red, the record\'s reason' => [['status' => 'approved', 'reason' => 'check failed: harness line cap'], 'red', 'check failed: harness line cap'],
    'refused, the last attempt\'s reason' => [['status' => 'approved', 'outcome' => ['attempts' => [
        ['state' => 'refused', 'reason' => 'dirty main', 'land_id' => 'lnd_3', 'time' => '2026-11-29T10:10:00Z'],
    ]]], 'refused', 'dirty main'],
]);

it('shows an expiry after the node claimed the land at the landing step, with its reason', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'expired', 'revision' => 51]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'expired', 'stage' => 'expired', 'revision' => 51,
            'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']])),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-step="approved" data-state="done"')
        ->assertSeeHtml('data-step="expired" data-state="current"')
        ->assertSee('The land claim lease expired without progress.')
        ->assertSeeHtml('data-test="land-late-outcome"')
        ->assertSee('Expired while landing. Waiting to hear whether it finished…')
        ->assertSeeHtml('wire:poll.5s="refreshLandRequest"');
});

it('keeps reading an expiry while landing and shows the late outcome the node reports', function () {
    meOnDirector(meAs('owner'));
    $expired = jobLandRequest(['status' => 'expired', 'stage' => 'expired', 'revision' => 51,
        'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']]);
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'expired', 'revision' => 51]]), more: [
        director('land-requests/act_land') => Http::sequence()
            ->push($expired)
            ->push($expired)
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landed', 'revision' => 52, 'outcome' => ['while_landing' => true, 'attempts' => [
                ['state' => 'landed', 'reason' => null, 'land_id' => 'lnd_late', 'time' => '2026-11-29T10:40:00Z', 'commit' => 'feed1a7e00112233']]]])),
    ]);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])->assertSeeHtml('data-test="land-late-outcome"');
    $page->call('refreshLandRequest')->assertSeeHtml('data-stage="expired"');
    $page->call('refreshLandRequest')
        ->assertSeeHtml('data-stage="landed"')
        ->assertSee('feed1a7e00112233')
        ->assertDontSeeHtml('data-test="land-late-outcome"')
        ->assertDontSeeHtml('wire:poll.5s="refreshLandRequest"');
});

it('reads the job too while it waits, and stops and offers Land again when the Director turns actions.land back on', function () {
    meOnDirector(meAs('owner'));
    $job = landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'expired', 'revision' => 51]]);
    // Registered first so it wins over fakeLandableLane's own job response (with Http::fake the first match wins).
    Http::fake([director('jobs/job_lane') => Http::sequence()->push($job)->push($job)->push([...$job, 'actions' => ['land' => true, 'cancel' => false]])]);
    fakeLandableLane($job, more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'expired', 'stage' => 'expired', 'revision' => 51,
            'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']])),
    ]);
    $reads = fn (string $path): int => collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->url() === director($path))->count();

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('wire:poll.5s="refreshLandRequest"')
        ->assertDontSeeHtml('data-test="request-land"');
    $page->call('refreshLandRequest')->assertSeeHtml('data-test="land-late-outcome"')->assertDontSeeHtml('data-test="request-land"');
    expect($reads('jobs/job_lane'))->toBe(2);

    $page->call('refreshLandRequest')
        ->assertSeeHtml('data-test="request-land"')
        ->assertDontSeeHtml('data-test="land-late-outcome"')
        ->assertDontSeeHtml('wire:poll.5s="refreshLandRequest"')
        ->assertSee('The land claim lease expired without progress.');
    $landReads = $reads('land-requests/act_land');

    $page->call('refreshLandRequest');
    expect($reads('jobs/job_lane'))->toBe(3)->and($reads('land-requests/act_land'))->toBe($landReads);
});

it('stops reading an expiry while landing after the safety cap even if the Director never ends the wait', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'expired', 'revision' => 51]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'expired', 'stage' => 'expired', 'revision' => 51,
            'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']])),
    ]);
    $reads = fn (): int => collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->url() === director('land-requests/act_land'))->count();

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])->assertSeeHtml('wire:poll.5s="refreshLandRequest"');
    $page->call('refreshLandRequest');
    expect($reads())->toBe(2);

    $this->travel(LandRequest::LateOutcomeSafetyCap)->seconds();
    $page->call('refreshLandRequest')
        ->assertDontSeeHtml('wire:poll.5s="refreshLandRequest"')
        ->assertDontSeeHtml('data-test="land-late-outcome"');
    expect($reads())->toBe(2);
});

it('shows an expiry before the claim after the pin, with its reason, even when it has one', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'expired', 'revision' => 51]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'expired', 'stage' => 'expired', 'revision' => 51,
            'outcome' => ['reason' => 'land request timed out']])),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-step="pinning" data-state="done"')
        ->assertDontSeeHtml('data-step="waiting_on_owner"')
        ->assertDontSeeHtml('data-step="approved"')
        ->assertSeeHtml('data-step="expired" data-state="current"')
        ->assertSee('land request timed out')
        ->assertDontSeeHtml('data-test="land-late-outcome"')
        ->assertDontSeeHtml('wire:poll.5s="refreshLandRequest"');
});

it('shows a stage it does not know as the raw word, and keeps following it', function () {
    meOnDirector(meAs('owner'));
    fakeLandableLane(landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'gating', 'revision' => 45]]), more: [
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'approved', 'stage' => 'gating', 'revision' => 45])),
    ]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-step="gating"')
        ->assertSee('gating')
        ->assertSeeHtml('wire:poll.5s="refreshLandRequest"');
});

it('follows the request while it moves and reads it again when the job names a new stage', function () {
    meOnDirector(meAs('owner'));
    $job = landableJob(['land_request' => ['id' => 'act_land', 'stage' => 'landing', 'revision' => 46]]);
    fakeLandableLane($job, more: [
        director('land-requests/act_land') => Http::sequence()
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landing', 'revision' => 46]))
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landing', 'revision' => 46]))
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landed', 'revision' => 47, 'outcome' => ['attempts' => [
                ['state' => 'landed', 'reason' => null, 'land_id' => 'lnd_9', 'time' => '2026-11-29T10:30:00Z', 'commit' => 'abcdef1234567890']]]])),
    ]);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])->assertSeeHtml('data-stage="landing"');
    $page->call('refreshLandRequest')->assertSeeHtml('data-stage="landing"');

    $page->call('applyStream', [['kind' => 'job', 'id' => 'job_lane', 'revision' => 30,
        'record' => [...$job, 'land_request' => ['id' => 'act_land', 'stage' => 'landed', 'revision' => 47], 'revision' => 30]]]);

    $page->assertSeeHtml('data-stage="landed"')->assertSee('abcdef1234567890');
});

it('lists a job-linked land on the approvals page with its pin and confirm, reading it from land-requests', function () {
    meOnDirector(meAs('owner'));
    Http::fake([
        director('action-approvals') => Http::response(['action_approvals' => [jobLandRequest(['diff_stat' => null])]]),
        director('action-approvals/act_land/decide') => Http::response(jobLandRequest(['status' => 'approved', 'stage' => 'approved', 'revision' => 43])),
        director('land-requests/act_land') => Http::response(jobLandRequest(['status' => 'approved', 'stage' => 'approved', 'revision' => 43])),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.approvals')
        ->assertSeeHtml('data-test="approvals-waiting"')
        ->assertSeeHtml('data-stage="waiting_on_owner"')
        ->assertSee('This check runs on your Mac with your full permissions (host mode).')
        ->assertSeeHtml('data-test="approval-job"')
        ->assertSeeHtml('data-test="approve-action"');

    $page->call('decideApproval', 'act_land', 'approve')
        ->assertSeeHtml('data-stage="approved"')
        ->assertSee('Nothing waits on you.');

    Http::assertSent(fn (Request $request) => $request->url() === director('action-approvals/act_land/decide') && $request->data() === ['decision' => 'approve', 'revision' => 42]);
    Http::assertSent(fn (Request $request) => $request->method() === 'GET' && $request->url() === director('land-requests/act_land'));
});

it('keeps a conversation land\'s decision body as it was, with no revision', function () {
    meOnDirector(meAs('owner'));
    $land = jobLandRequest(['job_id' => null, 'conversation_id' => 'con_1', 'stage' => null]);
    Http::fake([
        director('action-approvals') => Http::response(['action_approvals' => [$land]]),
        director('action-approvals/act_land/decide') => Http::response([...$land, 'status' => 'approved']),
        director('action-approvals/act_land') => Http::response([...$land, 'status' => 'approved']),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.approvals')
        ->assertDontSeeHtml('data-test="land-request-status"')
        ->call('decideApproval', 'act_land', 'approve');

    Http::assertSent(fn (Request $request) => $request->url() === director('action-approvals/act_land/decide') && $request->data() === ['decision' => 'approve']);
    Http::assertNotSent(fn (Request $request) => str_contains($request->url(), 'land-requests'));
});

it('offers Land only from the job\'s actions, and no cs land command either way', function (bool $withActions) {
    meOnDirector(meAs('owner'));
    $job = landableJob();
    if (! $withActions) {
        unset($job['actions']);
    }
    fakeLandableLane($job);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane']);
    $page->assertDontSee('cs land');
    $withActions ? $page->assertSeeHtml('data-test="request-land"') : $page->assertDontSeeHtml('data-test="request-land"');
})->with([
    'job carries actions (L4 Director)' => [true],
    'job has no actions (older Director)' => [false],
]);

/**
 * job_lane's page with its land request in $stage, as `land-requests/act_land` answers it.
 *
 * @param  array<string, mixed>  $over
 */
function laneWithLandRequest(string $stage, array $over = []): void
{
    meOnDirector(meAs('owner'));
    $request = jobLandRequest(['status' => 'approved', 'stage' => $stage, 'revision' => 60, ...$over]);
    fakeLandableLane(landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => $stage, 'revision' => 60,
        'progress' => $request['progress'] ?? null]]), more: [
            director('land-requests/act_land') => Http::response($request),
        ]);
}

it('shows the landing step in words, the earlier steps done, the elapsed time and failing rules so far', function () {
    laneWithLandRequest('landing', ['progress' => ['step' => 'gate', 'elapsed_s' => 72.4, 'rules_failed' => 3]]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeInOrder(['Inspecting the lane', 'Merging with main', 'Running the check', 'Committing'])
        ->assertSeeHtml('data-step="inspect" data-state="done"')
        ->assertSeeHtml('data-step="merge" data-state="done"')
        ->assertSeeHtml('data-step="gate" data-state="current"')
        ->assertSeeHtml('data-step="commit" data-state="ahead"')
        ->assertSee('1 min 12 s')
        ->assertSee('3 failing rules so far')
        ->assertDontSeeHtml('data-test="land-progress-done"');
});

it('shows rules done only when the node reports them, and no failing count at zero', function () {
    laneWithLandRequest('landing', ['progress' => ['step' => 'commit', 'elapsed_s' => 5, 'rules_failed' => 0, 'rules_done' => 41]]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSee('5 s')
        ->assertSee('41 rules done')
        ->assertDontSeeHtml('data-test="land-progress-failing"');
});

it('shows an unknown step as its word and survives ill-typed progress fields', function (mixed $progress, bool $shown) {
    laneWithLandRequest('landing', ['progress' => $progress]);

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])->assertSeeHtml('data-stage="landing"');
    $shown
        ? $page->assertSeeHtml('data-test="land-progress-step" data-step="verify"')->assertSee('verify')->assertDontSeeHtml('data-test="land-progress-elapsed"')
            ->assertDontSeeHtml('data-test="land-progress-failing"')
        : $page->assertDontSeeHtml('data-test="land-progress"');
})->with([
    'unknown step, wrong types' => [['step' => 'verify', 'elapsed_s' => 'soon', 'rules_failed' => '3', 'rules_done' => -1], true],
    'not reported yet' => [null, false],
    'not an object' => ['gate', false],
    'no step' => [['elapsed_s' => 3], false],
]);

it('shows a red land\'s reason, failing rules as plain text and its output tail', function () {
    laneWithLandRequest('red', ['outcome' => ['attempts' => [
        ['state' => 'failed', 'reason' => 'check failed: 2 rules', 'land_id' => 'lnd_1', 'time' => '2026-11-29T10:10:00Z',
            'failed' => ['FAIL harness line cap <b>x</b>', 'FAIL gateway spec'], 'output_tail' => "line one\n<script>alert(1)</script>"],
    ]]]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSeeHtml('data-test="land-red"')
        ->assertSee('check failed: 2 rules')
        ->assertSeeInOrder(['FAIL harness line cap', 'FAIL gateway spec'])
        ->assertSeeHtml('FAIL harness line cap &lt;b&gt;x&lt;/b&gt;')
        ->assertSeeHtml('&lt;script&gt;alert(1)&lt;/script&gt;')
        ->assertDontSeeHtml('<script>alert(1)</script>')
        ->assertSeeHtml('data-test="land-red-output"');
});

it('reads red detail from the outcome or the record when the attempt lacks it', function () {
    laneWithLandRequest('red', ['reason' => 'gate red', 'output_tail' => 'tail from the record',
        'outcome' => ['failed' => ['FAIL from the outcome'], 'attempts' => [['state' => 'failed', 'reason' => null, 'land_id' => 'lnd_1', 'time' => '2026-11-29T10:10:00Z']]]]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSee('gate red')
        ->assertSee('FAIL from the outcome')
        ->assertSee('tail from the record');
});

it('shows only the reason for a red land with no failed rules or output', function () {
    laneWithLandRequest('red', ['reason' => 'gate red', 'outcome' => null]);

    Livewire::test('pages::client.lane', ['job' => 'job_lane'])
        ->assertSee('gate red')
        ->assertDontSeeHtml('data-test="land-red-failed"')
        ->assertDontSeeHtml('data-test="land-red-output"');
});

it('reads the request again on a land_request.updated event for its job, and only then', function () {
    meOnDirector(meAs('owner'));
    $job = landableJob(['actions' => ['land' => false], 'land_request' => ['id' => 'act_land', 'stage' => 'landing', 'revision' => 60, 'progress' => null]]);
    fakeLandableLane($job, more: [
        director('land-requests/act_land') => Http::sequence()
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landing', 'revision' => 60, 'progress' => null]))
            ->push(jobLandRequest(['status' => 'approved', 'stage' => 'landing', 'revision' => 61, 'progress' => ['step' => 'merge', 'elapsed_s' => 2, 'rules_failed' => 0]])),
    ]);
    $reads = fn (): int => collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->url() === director('land-requests/act_land'))->count();

    $page = Livewire::test('pages::client.lane', ['job' => 'job_lane'])->assertDontSeeHtml('data-test="land-progress"');
    expect($reads())->toBe(1);

    // Another job's request, and the request as already held, read nothing.
    $page->call('applyStream', [
        ['kind' => 'land_request', 'id' => 'act_other', 'job_id' => 'job_other', 'revision' => 3, 'stage' => 'landing', 'progress' => null],
        ['kind' => 'land_request', 'id' => 'act_land', 'job_id' => 'job_lane', 'revision' => 60, 'stage' => 'landing', 'progress' => null],
    ]);
    expect($reads())->toBe(1);

    $page->call('applyStream', [['kind' => 'land_request', 'id' => 'act_land', 'job_id' => 'job_lane', 'revision' => 61, 'stage' => 'landing',
        'progress' => ['step' => 'merge', 'elapsed_s' => 2, 'rules_failed' => 0]]]);
    expect($reads())->toBe(2);
    $page->assertSeeHtml('data-test="land-progress" data-step="merge"');
    expect(collect(Http::recorded())->contains(fn (array $pair) => str_contains($pair[0]->url(), 'act_other')))->toBeFalse();
});

it('picks up a land request named by an event on the approvals page', function () {
    meOnDirector(meAs('owner'));
    Http::fake([
        director('action-approvals') => Http::response(['action_approvals' => []]),
        director('land-requests/act_land') => Http::response(jobLandRequest()),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.approvals')
        ->assertSee('Nothing waits on you.')
        ->call('applyStream', [['kind' => 'land_request', 'id' => 'act_land', 'job_id' => 'job_lane', 'revision' => 42, 'stage' => 'waiting_on_owner', 'progress' => null]])
        ->assertSeeHtml('data-approval="act_land"')
        ->assertSeeHtml('data-test="approve-action"');
});

it('reads a land request\'s stage from `stage` alone, never from its status', function () {
    expect(LandRequest::stage(['status' => 'needs_owner']))->toBe('')
        ->and(LandRequest::stage(['status' => 'expired', 'stage' => 'landing']))->toBe('landing');
});
