<?php

use App\Native\LandRequests;
use App\NativeComponents\Lane;
use App\NativeComponents\Waiting;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Native\Mobile\Testing\Native;

beforeEach(function () {
    isolateDevice();
});

const JobLandCommit = '1234567890abcdef1234567890abcdef12345678';
const JobLandBase = 'fedcba0987654321fedcba0987654321fedcba09';

function pairJobLandAs(bool $owner = true): void
{
    Http::fake([DirectorUrl.'/api/v1/client/me' => Http::response(['credential_id' => 'cred_ipad', 'owner' => $owner,
        'member' => ['id' => 'mem_me', 'display_name' => 'Sam'], 'role' => $owner ? 'owner' : 'member',
        'capabilities' => ['read_work', 'start_work', 'control_work', 'decide_run', 'approve_action']])]);
    pairDevice();
    Http::fake([DirectorUrl.'/api/v1/client/members' => Http::response(['members' => []])]);
}

/**
 * A finished, writable lane job the Director would land.
 *
 * @param  array<string, mixed>  $over
 * @return array<string, mixed>
 */
function landableJob(array $over = []): array
{
    return array_merge(['job_id' => 'job_code', 'intent_id' => 'int_1', 'node' => 'node-a', 'state' => 'done', 'created_at' => '2026-11-23T20:00:00Z',
        'meta' => ['phase' => 'coding'], 'run_id' => 'run_1', 'run_ids' => ['run_1'], 'cancel' => null, 'land' => null,
        'land_request' => null, 'actions' => ['land' => true, 'cancel' => false]], $over);
}

/**
 * A job-linked land request at a stage, pinned once past `pinning`.
 *
 * @param  array<string, mixed>  $over
 * @return array<string, mixed>
 */
function jobLandRequest(string $stage, array $over = []): array
{
    $pinned = $stage !== 'pinning';

    return array_merge(['id' => 'aa_land', 'kind' => 'land', 'conversation_id' => null, 'job_id' => 'job_code', 'target_run_id' => 'run_1',
        'repo' => 'contextstack', 'lane' => 'fix-widget', 'argv' => ['cs', 'land', 'contextstack', 'fix-widget'],
        'reason' => '', 'status' => $stage === 'waiting_on_owner' ? 'needs_owner' : 'pending', 'stage' => $stage, 'revision' => 42,
        'created_at' => '2026-11-29T10:00:00Z', 'assignee_member_id' => 'mem_me', 'actions' => ['decide' => true, 'answer' => true]],
        $pinned ? ['commit' => JobLandCommit, 'base' => JobLandBase, 'diff_stat' => '1 file changed, 2 insertions(+)',
            'protected' => false, 'tracing' => true, 'land_check' => 'host'] : [], $over);
}

/**
 * @param  array<string, mixed>  $job
 */
function fakeLandLane(array $job): void
{
    Http::fake([
        DirectorUrl.'/api/v1/client/jobs/job_code' => Http::response($job),
        DirectorUrl.'/api/v1/client/intents/int_1' => Http::response(['intent' => ['intent_id' => 'int_1', 'title' => 'Fix the widget',
            'meta' => ['repo' => 'contextstack', 'lane' => 'fix-widget']], 'jobs' => [$job],
            'runs' => [['run_id' => 'run_1', 'job_id' => 'job_code', 'verdict' => 'pass', 'decision' => null]]]),
        DirectorUrl.'/api/v1/client/runs/run_1/decision' => Http::response(['error' => 'Not found', 'code' => 'not_found'], 404),
    ]);
}

it('offers Land only when the job says so, and never infers it', function () {
    pairJobLandAs();
    fakeLandLane(landableJob(['actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertDontSee('Land request')->assertDontSee('cs land')
        ->call('requestLand');
    Http::assertNotSent(fn (Request $request) => str_ends_with($request->url(), '/jobs/job_code/land'));
});

it('offers no Land and no cs land command when the Director sends no actions', function () {
    pairJobLandAs();
    $job = landableJob();
    unset($job['actions'], $job['land_request']);
    fakeLandLane($job);

    Native::visit('/lanes/job_code')->assertDontSee('cs land')->assertDontSee('Land request')->call('requestLand');
    Http::assertNotSent(fn (Request $request) => str_ends_with($request->url(), '/jobs/job_code/land'));
});

it('asks to land, then follows the request from pinning to waiting on the owner', function () {
    pairJobLandAs();
    $state = ['job' => landableJob(), 'request' => jobLandRequest('pinning')];
    Http::fake([
        DirectorUrl.'/api/v1/client/jobs/job_code/land' => function () use (&$state) {
            $state['job'] = landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'pinning', 'revision' => 41], 'actions' => ['land' => false]]);

            return Http::response($state['request']);
        },
        DirectorUrl.'/api/v1/client/land-requests/aa_land' => function () use (&$state) {
            return Http::response($state['request']);
        },
        DirectorUrl.'/api/v1/client/jobs/job_code' => function () use (&$state) {
            return Http::response($state['job']);
        },
    ]);
    fakeLandLane(landableJob());

    $screen = Native::visit('/lanes/job_code')
        ->assertDontSee('cs land')
        ->tap('Land')
        ->assertSee('The node is pinning the commit to land.')
        ->assertDontSee('Review the pin');
    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && str_ends_with($request->url(), '/jobs/job_code/land')
        && $request->hasHeader('Idempotency-Key') && $request->body() === '{}');

    $state['request'] = jobLandRequest('waiting_on_owner');
    $screen->call('refresh')
        ->assertSee('Waiting for an owner to confirm the pin')
        ->assertSee('Review the pin and confirm')
        ->assertDontSee('Land again');
});

it('offers Land again exactly when the job\'s actions.land says so, whatever the request\'s stage', function (string $stage, bool $land) {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest($stage))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => $stage, 'revision' => 42], 'actions' => ['land' => $land, 'cancel' => false]]));

    $screen = Native::visit('/lanes/job_code');
    $land ? $screen->assertSee('Land again') : $screen->assertDontSee('Land again');
    expect($screen->instance()->canLand())->toBe($land);
})->with([
    'red, and the Director allows it' => ['red', true],
    'red, and the Director does not' => ['red', false],
    'pinning, and the Director allows it' => ['pinning', true],
    'expired while landing, still waiting' => ['expired', false],
]);

it('reads an existing request on load and never posts to find one', function (string $stage, string $words, string $detail) {
    pairJobLandAs();
    $attempts = [['state' => 'failed', 'reason' => 'gate red: 2 regressions', 'land_id' => 'land_1', 'time' => '2026-11-29T10:05:00Z']];
    if ($stage === 'landed') {
        $attempts[] = ['state' => 'landed', 'reason' => '', 'land_id' => 'land_2', 'time' => '2026-11-29T10:09:00Z', 'commit' => 'abc123landed'];
    }
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest($stage, ['status' => 'approved', 'outcome' => ['attempts' => $attempts]]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => $stage, 'revision' => 42], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertSee($words)->assertSee($detail);
    Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
})->with([
    'landed' => ['landed', 'Landed.', 'Landed commit abc123landed'],
    'red' => ['red', 'The land went red.', 'gate red: 2 regressions'],
    'unknown stage' => ['gate_progress', 'gate_progress', 'Land request'],
]);

it('says an expiry after the node claimed the land happened while landing, with its reason', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('expired', ['status' => 'expired',
        'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'expired', 'revision' => 42], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertSee('Expired while landing.')->assertSee('The land claim lease expired without progress.')
        ->assertSee('Expired while landing. Waiting to hear whether it finished…')
        ->assertDontSee('before it was confirmed');
});

it('keeps reading an expiry while landing on refresh and shows the late outcome the node reports', function () {
    pairJobLandAs();
    $state = ['request' => jobLandRequest('expired', ['status' => 'expired',
        'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']])];
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => function () use (&$state) {
        return Http::response($state['request']);
    }]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'expired', 'revision' => 42], 'actions' => ['land' => false]]));

    $screen = Native::visit('/lanes/job_code')->assertSee('Waiting to hear whether it finished');

    $state['request'] = jobLandRequest('landed', ['status' => 'approved', 'revision' => 43, 'outcome' => ['while_landing' => true, 'attempts' => [
        ['state' => 'landed', 'reason' => null, 'land_id' => 'land_late', 'time' => '2026-11-29T10:40:00Z', 'commit' => 'feed1a7elate']]]]);
    $screen->call('refresh')->assertSee('Landed.')->assertSee('feed1a7elate')->assertDontSee('Waiting to hear');
});

it('stops waiting and offers Land again once the Director turns the job\'s actions.land back on', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('expired', ['status' => 'expired',
        'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']]))]);
    $state = ['job' => landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'expired', 'revision' => 42], 'actions' => ['land' => false]])];
    // Registered first so it wins over fakeLandLane's fixed job (with Http::fake the first match wins).
    Http::fake([DirectorUrl.'/api/v1/client/jobs/job_code' => function () use (&$state) {
        return Http::response($state['job']);
    }]);
    fakeLandLane($state['job']);
    $reads = fn (): int => collect(Http::recorded())->filter(fn (array $pair) => str_ends_with($pair[0]->url(), '/land-requests/aa_land'))->count();

    $screen = Native::visit('/lanes/job_code')->assertSee('Waiting to hear')->assertDontSee('Land again');
    $screen->call('refresh');
    expect($reads())->toBe(2);

    $state['job'] = [...$state['job'], 'actions' => ['land' => true]];
    $screen->call('refresh')->assertDontSee('Waiting to hear')->assertSee('Land again')->assertSee('The land claim lease expired without progress.');
    $screen->call('refresh');
    expect($reads())->toBe(2);
});

it('stops reading an expiry while landing after the safety cap even if the Director never ends the wait', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('expired', ['status' => 'expired',
        'outcome' => ['while_landing' => true, 'reason' => 'The land claim lease expired without progress.']]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'expired', 'revision' => 42], 'actions' => ['land' => false]]));
    $reads = fn (): int => collect(Http::recorded())->filter(fn (array $pair) => str_ends_with($pair[0]->url(), '/land-requests/aa_land'))->count();

    $screen = Native::visit('/lanes/job_code');
    $screen->call('refresh');
    expect($reads())->toBe(2);

    $this->travel(LandRequests::LateOutcomeSafetyCap)->seconds();
    $screen->call('refresh')->assertDontSee('Waiting to hear')->assertSee('The land claim lease expired without progress.');
    $screen->call('refresh');
    expect($reads())->toBe(2);
});

it('says an expiry without the while_landing marker happened before the confirm, even with a reason', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('expired', ['status' => 'expired',
        'outcome' => ['reason' => 'land request timed out']]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'expired', 'revision' => 42], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertSee('Expired before it was confirmed. Nothing was landed.')->assertSee('land request timed out')
        ->assertDontSee('while landing');
});

it('says why a land waits on the owner when the Director gives a review reason, and nothing when it does not', function (string $reason) {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('waiting_on_owner', ['review_reason' => $reason]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'waiting_on_owner', 'revision' => 42], 'actions' => ['land' => false]]));

    $screen = Native::visit('/lanes/job_code')->assertSee('Pinned. Waiting for an owner to confirm the pin.');
    $reason !== '' ? $screen->assertSee($reason) : $screen->assertDontSee('waiting for owner:');
})->with([
    'a lead land that is not eligible' => ['waiting for owner: check runs in host mode'],
    'an owner\'s own land' => [''],
]);

it('shows the refusal when the Director will not land the job', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/jobs/job_code/land' => Http::response(['error' => 'Conflict', 'code' => 'conflict', 'detail' => 'The job is no longer the lane\'s current job.'], 409)]);
    fakeLandLane(landableJob());

    Native::visit('/lanes/job_code')->tap('Land')->assertSee('no longer the lane');
});

it('lists a job land with its pin and confirms it with the revision on the tap, with no unlock prompt', function () {
    pairJobLandAs();
    $state = ['record' => jobLandRequest('waiting_on_owner')];
    Http::fake([
        DirectorUrl.'/api/v1/client/action-approvals/aa_land/decide' => function () use (&$state) {
            $state['record'] = jobLandRequest('approved', ['status' => 'approved']);

            return Http::response($state['record']);
        },
        DirectorUrl.'/api/v1/client/action-approvals/aa_land' => function () use (&$state) {
            return Http::response($state['record']);
        },
        DirectorUrl.'/api/v1/client/action-approvals?*' => function () use (&$state) {
            return Http::response(['action_approvals' => $state['record']['status'] === 'needs_owner' ? [$state['record']] : []]);
        },
        DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []]),
        DirectorUrl.'/api/v1/client/projects' => Http::response(['projects' => []]),
    ]);

    Native::test(Waiting::class)
        ->assertSee('Land contextstack · fix-widget')
        ->assertSee('Land approval')
        ->call('select', 'aa_land')
        ->assertSee('1234567890ab')
        ->assertSee(JobLandCommit)
        ->assertSee('Onto '.JobLandBase)
        ->assertSee('1 file changed, 2 insertions(+)')
        ->assertSee('Changes protected paths: No')
        ->assertSee('Changes tracing/: Yes')
        ->assertSee('This check runs on your Mac with your full permissions (host mode).')
        ->assertSee('Job job_code · run run_1')
        ->tap('Approve')
        ->assertNativeNotCalled('Biometric.Prompt')
        ->assertSet('selected', 'aa_land')
        ->assertSee('Confirmed. Waiting for the node to start the land.');
    Http::assertSent(fn (Request $request) => str_ends_with($request->url(), '/aa_land/decide')
        && $request['decision'] === 'approve' && $request['revision'] === 42);
});

it('says the lane changed on a stale pin, shows the new pin and does not retry', function () {
    pairJobLandAs();
    $state = ['record' => jobLandRequest('waiting_on_owner')];
    Http::fake([
        DirectorUrl.'/api/v1/client/action-approvals/aa_land/decide' => function () use (&$state) {
            $state['record'] = jobLandRequest('waiting_on_owner', ['revision' => 43, 'commit' => str_repeat('9', 40)]);

            return Http::response(['error' => 'Conflict', 'code' => 'conflict', 'detail' => 'stale revision'], 409);
        },
        DirectorUrl.'/api/v1/client/action-approvals?*' => function () use (&$state) {
            return Http::response(['action_approvals' => [$state['record']]]);
        },
        DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []]),
        DirectorUrl.'/api/v1/client/projects' => Http::response(['projects' => []]),
    ]);

    Native::test(Waiting::class)->call('select', 'aa_land')->tap('Approve')
        ->assertSee('The lane changed since this was pinned; review the new pin.')
        ->assertSet('selected', 'aa_land')
        ->assertSee(str_repeat('9', 40));
    expect(collect(Http::recorded())->filter(fn (array $pair) => str_ends_with($pair[0]->url(), '/decide'))->count())->toBe(1);
});

it('denies a job land with no unlock prompt', function () {
    pairJobLandAs();
    Http::fake([
        DirectorUrl.'/api/v1/client/action-approvals/aa_land/decide' => Http::response(jobLandRequest('denied', ['status' => 'denied'])),
        DirectorUrl.'/api/v1/client/action-approvals?*' => Http::response(['action_approvals' => [jobLandRequest('waiting_on_owner')]]),
        DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []]),
        DirectorUrl.'/api/v1/client/projects' => Http::response(['projects' => []]),
    ]);

    Native::test(Waiting::class)->call('select', 'aa_land')->tap('Deny')->assertNativeNotCalled('Biometric.Prompt');
    Http::assertSent(fn (Request $request) => str_ends_with($request->url(), '/aa_land/decide') && $request['decision'] === 'deny');
});

it('confirms a conversation land without a revision, as before', function () {
    pairJobLandAs();
    $conversationLand = jobLandRequest('waiting_on_owner', ['conversation_id' => 'con_1']);
    unset($conversationLand['job_id'], $conversationLand['stage'], $conversationLand['diff_stat'], $conversationLand['land_check']);
    Http::fake([
        DirectorUrl.'/api/v1/client/action-approvals/aa_land/decide' => Http::response(array_merge($conversationLand, ['status' => 'approved'])),
        DirectorUrl.'/api/v1/client/action-approvals?*' => Http::response(['action_approvals' => [$conversationLand]]),
        DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []]),
        DirectorUrl.'/api/v1/client/projects' => Http::response(['projects' => []]),
    ]);

    Native::test(Waiting::class)->call('select', 'aa_land')->assertDontSee('host mode')->tap('Approve')->assertNativeNotCalled('Biometric.Prompt');
    Http::assertSent(fn (Request $request) => str_ends_with($request->url(), '/aa_land/decide') && $request['decision'] === 'approve'
        && ! isset($request['revision']));
});

it('shows a landing request\'s steps, elapsed time and failing rules so far', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('landing', ['status' => 'approved',
        'progress' => ['step' => 'gate', 'elapsed_s' => 72.6, 'rules_failed' => 3]]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'landing', 'revision' => 42, 'progress' => null], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')
        ->assertSee('Inspecting the lane')
        ->assertSee('Merging with main')
        ->assertSee('Running the check')
        ->assertSee('Committing')
        ->assertSee('1 min 12 s')
        ->assertSee('3 failing rules so far')
        ->assertDontSee('rules done');
});

it('marks the steps before the current one done', function () {
    $states = fn (array $progress) => array_column(LandRequests::steps(['progress' => $progress]), 'state', 'label');

    expect($states(['step' => 'gate']))->toBe(['Inspecting the lane' => 'done', 'Merging with main' => 'done',
        'Running the check' => 'running', 'Committing' => 'waiting'])
        ->and($states(['step' => 'warm_cache']))->toBe(['Inspecting the lane' => 'waiting', 'Merging with main' => 'waiting',
            'Running the check' => 'waiting', 'Committing' => 'waiting', 'warm_cache' => 'running'])
        ->and(LandRequests::rulesDone(['progress' => ['rules_done' => 41]]))->toBe('41 rules done')
        ->and(LandRequests::elapsed(['progress' => ['elapsed_s' => 5]]))->toBe('5 s')
        ->and(LandRequests::elapsed(['progress' => ['elapsed_s' => 3725]]))->toBe('1 h 2 min');
});

it('shows an unknown step raw and survives ill-typed progress', function (mixed $progress, string $see) {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('landing', ['status' => 'approved', 'progress' => $progress]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'landing', 'revision' => 42], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertSee($see)->assertDontSee('failing rules')->assertDontSee('could not');
})->with([
    'unknown step' => [['step' => 'warm_cache', 'elapsed_s' => 2, 'rules_failed' => 0], 'warm_cache'],
    'progress is a string' => ['soon', 'Running the check'],
    'fields ill-typed' => [['step' => ['gate'], 'elapsed_s' => 'long', 'rules_failed' => '3', 'rules_done' => -1], 'Committing'],
    'no progress yet' => [null, 'Inspecting the lane'],
]);

it('shows a red land\'s reason, failing rules and output tail from the failed attempt', function () {
    pairJobLandAs();
    $attempts = [['state' => 'failed', 'reason' => 'gate red: 2 rules', 'land_id' => 'land_1', 'time' => '2026-11-29T10:05:00Z',
        'failed' => ['FAIL cs/check: lint', 'FAIL regression py-core-units'], 'output_tail' => "\e[31mtraceback line 1\e[0m\nline 2"]];
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('red', ['status' => 'approved',
        'outcome' => ['attempts' => $attempts, 'failed' => ['ignored outcome rule']]]))]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'red', 'revision' => 42], 'actions' => ['land' => true]]));

    Native::visit('/lanes/job_code')
        ->assertSee('The land went red.')
        ->assertSee('gate red: 2 rules')
        ->assertSee('FAIL cs/check: lint')
        ->assertSee('FAIL regression py-core-units')
        ->assertDontSee('ignored outcome rule')
        ->assertSee("traceback line 1\nline 2")
        ->assertSee('Land again');
});

it('reads red detail from the outcome or the record when the attempt has none', function () {
    expect(LandRequests::failedRules(['outcome' => ['attempts' => [['state' => 'failed']], 'failed' => ['from outcome']]]))->toBe(['from outcome'])
        ->and(LandRequests::outputTail(['output_tail' => 'from record', 'outcome' => ['attempts' => []]]))->toBe('from record')
        ->and(LandRequests::failedRules(['failed' => 'not a list', 'outcome' => 'nope']))->toBe([])
        ->and(LandRequests::outputTail(['output_tail' => "bad \xff utf8"]))->toBe('')
        ->and(LandRequests::outputTail(['output_tail' => "a\u{202E}b"]))->toBe('a\u{202E}b');
});

it('shows a failed or refused command-line land and its reason, read-only', function (string $state, ?string $reason, string $heading, string $words) {
    pairJobLandAs();
    fakeLandLane(landableJob(['land' => ['land_id' => 'lnd_1', 'run_id' => 'run_1', 'job_id' => 'job_code', 'state' => $state, 'commit' => null,
        'reason' => $reason], 'land_state' => $state, 'actions' => ['land' => false, 'cancel' => false]]));

    Native::visit('/lanes/job_code')->assertSee($heading)->assertSee($words)
        ->assertDontSee('Land request')->assertDontSee('cs land')->assertDontSee('Land again')->assertDontSee('Landed.');
    Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
})->with([
    'failed' => ['failed', 'check red: tests/foo failed', 'Landing failed', 'check red: tests/foo failed'],
    'refused' => ['refused', 'conflict', 'Landing was refused', 'conflict'],
    'refused without a reason' => ['refused', null, 'Landing was refused', 'No reason was recorded.'],
]);

it('shows the land request instead of a failed command-line land when the job has one', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('waiting_on_owner'))]);
    fakeLandLane(landableJob(['land' => ['land_id' => 'lnd_1', 'state' => 'failed', 'commit' => null, 'reason' => 'check red: tests/foo failed'],
        'land_state' => 'failed', 'land_request' => ['id' => 'aa_land', 'stage' => 'waiting_on_owner', 'revision' => 42], 'actions' => ['land' => false]]));

    Native::visit('/lanes/job_code')->assertSee('Land request')
        ->assertDontSee('Landing failed')->assertDontSee('check red: tests/foo failed');
});

/**
 * A lane whose newest land request went red, with the request's own actions (or none when null).
 *
 * @param  array<string, bool>|null  $actions
 */
function fakeRedLand(?array $actions, string $stage = 'red'): void
{
    $request = jobLandRequest($stage, ['status' => 'approved', 'reason' => 'gate red: 2 rules']);
    if ($actions === null) {
        unset($request['actions']);
    } else {
        $request['actions'] = [...$request['actions'], ...$actions];
    }
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response($request)]);
    fakeLandLane(landableJob(['land_request' => ['id' => 'aa_land', 'stage' => $stage, 'revision' => 42], 'actions' => ['land' => false]]));
}

it('offers Retry and Send back exactly when the red request\'s own actions say so', function (?array $actions, string $stage, bool $retry, bool $sendBack) {
    pairJobLandAs();
    fakeRedLand($actions, $stage);

    $screen = Native::visit('/lanes/job_code');
    $retry ? $screen->assertSee('Retry the land') : $screen->assertDontSee('Retry the land');
    $sendBack ? $screen->assertSee('Send back') : $screen->assertDontSee('Send back');
    expect($screen->instance()->canRetryLand())->toBe($retry)
        ->and($screen->instance()->canSendBack())->toBe($sendBack);
})->with([
    'no actions' => [null, 'red', false, false],
    'both false' => [['retry' => false, 'send_back' => false], 'red', false, false],
    'retry only' => [['retry' => true, 'send_back' => false], 'red', true, false],
    'send back only' => [['retry' => false, 'send_back' => true], 'red', false, true],
    'both true' => [['retry' => true, 'send_back' => true], 'red', true, true],
    'true outside red' => [['retry' => true, 'send_back' => true], 'landed', false, false],
]);

it('sends nothing when Retry or Send back is called without the action', function (?array $actions) {
    pairJobLandAs();
    fakeRedLand($actions);

    Native::visit('/lanes/job_code')->set('sendBackNote', 'try again')->call('retryLand')->call('sendBackLand');
    Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
})->with([
    'no actions' => [null],
    'both false' => [['retry' => false, 'send_back' => false]],
]);

it('retries a red land with a keyed empty body, then follows the new request', function () {
    pairJobLandAs();
    $state = ['new' => jobLandRequest('pinning', ['id' => 'aa_land2', 'actions' => ['decide' => false, 'retry' => false, 'send_back' => false]])];
    Http::fake([
        DirectorUrl.'/api/v1/client/land-requests/aa_land/retry' => Http::response($state['new']),
        DirectorUrl.'/api/v1/client/land-requests/aa_land2' => function () use (&$state) {
            return Http::response($state['new']);
        },
    ]);
    fakeRedLand(['retry' => true, 'send_back' => true]);

    $screen = Native::visit('/lanes/job_code')->assertSee('The land went red.')
        ->tap('Retry the land')
        ->assertSee('The node is pinning the commit to land.')
        ->assertDontSee('Retry the land')->assertDontSee('Send back');
    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === DirectorUrl.'/api/v1/client/land-requests/aa_land/retry'
        && $request->hasHeader('Idempotency-Key') && $request->body() === '{}');

    // The job still names the red request; the screen keeps following the new one.
    $state['new'] = jobLandRequest('waiting_on_owner', ['id' => 'aa_land2']);
    $screen->call('refresh')->assertSee('Waiting for an owner to confirm the pin')->assertDontSee('The land went red.');
});

it('sends a red land back with or without a note, then links to the new job', function (string $note, string $body) {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/send-back' => Http::response(['job_id' => 'job_next', 'intent_id' => 'int_1', 'state' => 'queued'])]);
    fakeRedLand(['retry' => false, 'send_back' => true]);

    $screen = Native::visit('/lanes/job_code')->assertDontSee('Sent back as a new job')
        ->set('sendBackNote', $note)
        ->tap('Send back')
        ->assertSee('Sent back as a new job');
    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === DirectorUrl.'/api/v1/client/land-requests/aa_land/send-back'
        && $request->hasHeader('Idempotency-Key') && $request->body() === $body);
    expect($screen->instance()->sentBackJobId)->toBe('job_next')
        ->and($screen->instance()->sendBackNote)->toBe('');
    $screen->tap('Sent back as a new job')->assertNavigatedTo('/lanes/job_next');
})->with([
    'with a note' => ['Mind the lint rule.', '{"note":"Mind the lint rule."}'],
    'without one' => ['', '{}'],
]);

it('offers no second Send back for a red request already sent back from this screen', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/send-back' => Http::response(['job_id' => 'job_next', 'intent_id' => 'int_1', 'state' => 'queued'])]);
    fakeRedLand(['retry' => false, 'send_back' => true]);

    Native::visit('/lanes/job_code')->tap('Send back')->assertSee('Sent back as a new job')
        ->assertDontSee('Send back')
        ->call('sendBackLand');

    expect(collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->method() === 'POST')->count())->toBe(1);
});

/**
 * A lane whose first send-back is answered by `$state['answers'][0]` (a lost answer) and the check by the next. Once
 * `$state['moved']` is set, the red request no longer offers Send back and the lane lists a newer job.
 *
 * @param  array{moved: bool, stage: string, answers: list<mixed>}  $state
 */
function fakeLostSendBack(array &$state): void
{
    $red = jobLandRequest('red', ['status' => 'approved', 'reason' => 'gate red: 2 rules']);
    $job = landableJob(['land_request' => ['id' => 'aa_land', 'stage' => 'red', 'revision' => 42], 'actions' => ['land' => false]]);
    Http::fake([
        DirectorUrl.'/api/v1/client/land-requests/aa_land/send-back' => function (Request $request) use (&$state) {
            $answer = array_shift($state['answers']);

            return $answer === 'lost' ? Http::failedConnection()($request) : Http::response(...$answer);
        },
        DirectorUrl.'/api/v1/client/land-requests/aa_land' => function () use (&$state, $red) {
            return Http::response([...$red, 'stage' => $state['stage'], 'actions' => [...$red['actions'], 'retry' => false, 'send_back' => ! $state['moved']]]);
        },
        DirectorUrl.'/api/v1/client/intents/int_1' => function () use (&$state, $job) {
            $next = ['job_id' => 'job_teammate', 'intent_id' => 'int_1', 'state' => 'queued', 'created_at' => '2026-11-30T10:00:00Z'];

            return Http::response(['intent' => ['intent_id' => 'int_1', 'title' => 'Fix the widget', 'meta' => ['repo' => 'contextstack', 'lane' => 'fix-widget']],
                'jobs' => $state['moved'] ? [$next, $job] : [$job],
                'runs' => [['run_id' => 'run_1', 'job_id' => 'job_code', 'verdict' => 'pass', 'decision' => null]]]);
        },
    ]);
    fakeLandLane($job);
}

/**
 * @return list<array{string, list<string>}> every POST, as its body and Idempotency-Key
 */
function landPosts(): array
{
    return array_values(collect(Http::recorded(fn (Request $request) => $request->method() === 'POST'))
        ->map(fn (array $pair): array => [$pair[0]->body(), $pair[0]->header('Idempotency-Key')])->all());
}

it('finds out whether a lost send-back arrived by repeating it exactly, and links its job', function (mixed $first, string $note, int $status, array $headers, string $words) {
    pairJobLandAs();
    $state = ['moved' => false, 'stage' => 'red', 'answers' => [$first, [['job_id' => 'job_next', 'intent_id' => 'int_1', 'state' => 'queued'], $status, $headers]]];
    fakeLostSendBack($state);

    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', $note)->tap('Send back')->assertSee('Sending again with the same note is safe');
    $state['moved'] = true;
    // Reading the lane sends nothing, and a newer job on it proves nothing.
    $screen->call('refresh')->assertSee(Lane::SendBackUnknown)->assertDontSee('Sent back as a new job');
    expect(landPosts())->toHaveCount(1);

    $screen->tap('Check whether it arrived')->assertSee($words)->assertDontSee('Check whether it arrived');
    $posts = landPosts();
    expect($posts)->toHaveCount(2)->and($posts[1])->toBe($posts[0])
        ->and($screen->instance()->sentBackJobId)->toBe('job_next')
        ->and($screen->instance()->sendBackPending)->toBeNull()
        ->and($screen->instance()->sendBackNote)->toBe('');
    $screen->tap($words)->assertNavigatedTo('/lanes/job_next');
})->with([
    'it had arrived' => ['lost', 'first note', 200, ['Idempotent-Replayed' => 'true'], 'Your earlier Send back had arrived'],
    'it goes out now' => ['lost', 'first note', 201, [], 'Sent back as a new job'],
    'no note' => ['lost', '', 200, ['Idempotent-Replayed' => 'true'], 'Your earlier Send back had arrived'],
    'a note with lines' => ['lost', "two\r\nlines", 200, ['Idempotent-Replayed' => 'true'], 'Your earlier Send back had arrived'],
    'a 502 after the write' => [['Bad Gateway', 502], 'first note', 200, ['Idempotent-Replayed' => 'true'], 'Your earlier Send back had arrived'],
    'the Director\'s own 500' => [[['error' => 'x', 'code' => 'internal', 'detail' => 'boom'], 500], 'first note', 200, ['Idempotent-Replayed' => 'true'], 'Your earlier Send back had arrived'],
]);

it('says a lost send-back never arrived only when a still-red request refuses it as the Director\'s record shows', function (string $code) {
    pairJobLandAs();
    $state = ['moved' => false, 'stage' => 'red', 'answers' => ['lost', [['error' => 'Conflict', 'code' => $code, 'detail' => 'the lane moved on'], 409]]];
    fakeLostSendBack($state);

    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', 'first note')->tap('Send back');
    $state['moved'] = true;
    $screen->call('refresh')->tap('Check whether it arrived')->assertSee(Lane::SendBackUndelivered)->assertSee('Your note, kept here:')
        ->assertDontSee('Check whether it arrived')->assertDontSee('Sent back as a new job');
    expect($screen->instance()->sendBackNote)->toBe('first note')
        ->and($screen->instance()->sendBackPending)->toBeNull()
        ->and($screen->instance()->sentBackJobId)->toBe('');
})->with(['conflict', 'intent_finished']);

it('keeps a lost send-back unknown, with its note and key, when the answer proves nothing', function (mixed $check, string $stage) {
    pairJobLandAs();
    $state = ['moved' => false, 'stage' => 'red', 'answers' => ['lost', $check, [['job_id' => 'job_next'], 200, ['Idempotent-Replayed' => 'true']]]];
    fakeLostSendBack($state);

    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', 'first note')->tap('Send back');
    $state['moved'] = true;
    $state['stage'] = $stage;
    $screen->call('refresh')->tap('Check whether it arrived')->assertSee('Check whether it arrived')->assertDontSee(Lane::SendBackUndelivered);
    expect($screen->instance()->sendBackPending)->toBe('first note')->and($screen->instance()->sentBackJobId)->toBe('');

    // The next check still repeats the first request.
    $screen->tap('Check whether it arrived')->assertSee('Your earlier Send back had arrived');
    $posts = landPosts();
    expect($posts)->toHaveCount(3)->and($posts[1])->toBe($posts[0])->and($posts[2])->toBe($posts[0]);
})->with([
    'the key names another write' => [[['error' => 'x', 'code' => 'idempotency_conflict', 'detail' => 'x'], 409], 'red'],
    'another 409' => [[['error' => 'x', 'code' => 'something_new', 'detail' => 'x'], 409], 'red'],
    'no longer red' => [[['error' => 'x', 'code' => 'conflict', 'detail' => 'x'], 409], 'landed'],
    'forbidden' => [[['error' => 'x', 'code' => 'forbidden', 'detail' => 'x'], 403], 'red'],
    'not found' => [[['error' => 'x', 'code' => 'not_found', 'detail' => 'x'], 404], 'red'],
    'unprocessable' => [[['error' => 'x', 'code' => 'invalid_request', 'detail' => 'x'], 422], 'red'],
    'too many' => [[['error' => 'x', 'code' => 'rate_limited', 'detail' => 'x'], 429], 'red'],
    'lost again' => ['lost', 'red'],
    'a 502 again' => [['Bad Gateway', 502], 'red'],
]);

it('keeps a lost send-back\'s note on screen when the Director refuses the credential', function (string $where) {
    pairJobLandAs();
    $state = ['moved' => false, 'stage' => 'red', 'answers' => ['lost', [['error' => 'Unauthorized', 'code' => 'unauthenticated'], 401]], 'refuse' => false];
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land' => function () use (&$state) {
        return $state['refuse'] ? Http::response(['error' => 'Unauthorized', 'code' => 'unauthenticated'], 401) : null;
    }]);
    fakeLostSendBack($state);

    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', 'first note')->tap('Send back');
    $state['moved'] = true;
    $screen->call('refresh');
    $state['refuse'] = $where === 'the read before it';
    $screen->tap('Check whether it arrived')->assertSet('signedOut', true)
        ->assertSee(Lane::SendBackSignedOut)->assertSee('first note')->assertSee('Pair again')
        ->assertDontSee('Check whether it arrived')->assertDontSee('Fix the widget');

    // Nothing more is sent for it from here.
    $posts = count(landPosts());
    $screen->call('sendBackLand');
    expect(landPosts())->toHaveCount($posts);
})->with(['the check itself', 'the read before it']);

it('neither shows nor sends a note once this device has another credential, and keeps it while that is unknown', function () {
    pairJobLandAs();
    $state = ['moved' => false, 'stage' => 'red', 'answers' => ['lost']];
    fakeLostSendBack($state);
    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', 'first note')->tap('Send back');
    $state['moved'] = true;
    $screen->call('refresh')->assertSee('first note');

    // The Keychain cannot be read just now.
    $record = json_encode(savedPairing());
    Native::fakeBridge()->respondTo('SecureStorage.Get', fn (): array => ['status' => 'error', 'code' => 'x', 'message' => 'x']);
    $screen->call('refresh');
    expect($screen->instance()->sendBackPending)->toBe('first note');
    Native::fakeBridge()->respondTo('SecureStorage.Get', fn (): array => ['value' => $record]);
    $screen->call('refresh')->assertSee('first note');

    // Paired as someone else.
    $other = json_encode([...json_decode($record, true), 'credential_id' => 'cred_other', 'token' => 'csd_other']);
    Native::fakeBridge()->respondTo('SecureStorage.Get', fn (): array => ['value' => $other]);
    $screen->call('sendBackLand')->assertDontSee('first note')->assertDontSee('Check whether it arrived');
    expect(landPosts())->toHaveCount(1)->and($screen->instance()->sendBackPending)->toBeNull();
});

it('keeps the Retry key when a 5xx may have followed the write', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/retry' => Http::response('Bad Gateway', 502)]);
    fakeRedLand(['retry' => true, 'send_back' => false]);

    Native::visit('/lanes/job_code')->tap('Retry the land')->assertSee('Retrying again is safe')->tap('Retry the land');

    $posts = landPosts();
    expect($posts)->toHaveCount(2)->and($posts[1])->toBe($posts[0]);
});

it('keeps a lost send-back\'s note until the Director answers, so asking again never starts a second job', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/send-back' => Http::sequence()
        ->pushFailedConnection()
        ->push(['job_id' => 'job_next', 'intent_id' => 'int_1', 'state' => 'queued'], 201)]);
    fakeRedLand(['retry' => false, 'send_back' => true]);
    $posts = fn () => collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->method() === 'POST')
        ->map(fn (array $pair) => [$pair[0]->body(), $pair[0]->header('Idempotency-Key')])->values();

    $screen = Native::visit('/lanes/job_code')->set('sendBackNote', 'first note')->tap('Send back')
        ->assertSee('Sending again with the same note is safe');
    expect($screen->instance()->sendBackPending)->toBe('first note');

    $screen->set('sendBackNote', 'a different note')->tap('Send back')->assertSee('will not start a second job');
    expect($screen->instance()->sendBackNote)->toBe('first note')->and($posts())->toHaveCount(1);

    $screen->tap('Send back')->assertSee('Sent back as a new job');
    $sent = $posts();
    expect($sent)->toHaveCount(2)->and($sent[1])->toBe($sent[0])->and($sent[0][0])->toBe('{"note":"first note"}')
        ->and($screen->instance()->sendBackPending)->toBeNull();
});

it('refuses a send-back note over 4,000 bytes and sends nothing', function () {
    pairJobLandAs();
    fakeRedLand(['retry' => false, 'send_back' => true]);

    // 2,001 two-byte characters: under 4,000 characters but over 4,000 bytes.
    Native::visit('/lanes/job_code')->set('sendBackNote', str_repeat('é', 2001))->tap('Send back')
        ->assertSee('The note is too long: keep it to 4,000 bytes. Nothing was sent.')
        ->assertDontSee('Sent back as a new job');
    Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
});

it('shows the Director\'s reason when a retry or send-back is refused with 409', function (string $button, string $path) {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/'.$path => Http::response(['error' => 'Conflict', 'code' => 'conflict',
        'detail' => 'the land request is no longer in the required state'], 409)]);
    fakeRedLand(['retry' => true, 'send_back' => true]);

    Native::visit('/lanes/job_code')->tap($button)
        ->assertSee('the land request is no longer in the required state')
        ->assertDontSee('Sent back as a new job')
        ->assertSee('The land went red.');
    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === DirectorUrl.'/api/v1/client/land-requests/aa_land/'.$path);
    expect(collect(Http::recorded())->filter(fn (array $pair) => $pair[0]->method() === 'GET' && $pair[0]->url() === DirectorUrl.'/api/v1/client/land-requests/aa_land')->count())
        ->toBeGreaterThanOrEqual(2);
})->with([
    'retry' => ['Retry the land', 'retry'],
    'send back' => ['Send back', 'send-back'],
]);

it('reads the job\'s land request after a lost land answer, and asks for none again', function () {
    pairJobLandAs();
    $job = landableJob();
    $state = ['job' => $job];
    Http::fake([
        DirectorUrl.'/api/v1/client/jobs/job_code/land' => Http::response('Bad Gateway', 502),
        DirectorUrl.'/api/v1/client/land-requests/aa_land' => Http::response(jobLandRequest('pinning')),
        DirectorUrl.'/api/v1/client/jobs/job_code' => function () use (&$state) {
            return Http::response($state['job']);
        },
    ]);
    fakeLandLane($job);
    $screen = Native::visit('/lanes/job_code');
    $state['job'] = [...$job, 'land_request' => ['id' => 'aa_land', 'stage' => 'pinning', 'revision' => 41], 'actions' => ['land' => false]];

    $screen->tap('Land')->assertSee('ask again only if no new land request shows')->assertSee('The node is pinning the commit to land.')->assertDontSee('Land again');
    expect(landPosts())->toHaveCount(1);
});

it('retries a red land under one key after a 5xx', function () {
    pairJobLandAs();
    Http::fake([DirectorUrl.'/api/v1/client/land-requests/aa_land/retry' => Http::sequence()->push('Bad Gateway', 502)->push('Bad Gateway', 502)]);
    fakeRedLand(['retry' => true, 'send_back' => false]);

    Native::visit('/lanes/job_code')->call('retryLand')->call('retryLand');
    $posts = landPosts();
    expect($posts)->toHaveCount(2)->and($posts[1])->toBe($posts[0]);
});

it('does not say to ask for a land again when the job could not be read after a lost answer', function () {
    pairJobLandAs();
    $written = false;
    Http::fake(function (Request $request) use (&$written) {
        $written = $written || str_ends_with($request->url(), '/jobs/job_code/land');

        return $written ? Http::response('Bad Gateway', 502) : null;
    });
    fakeLandLane(landableJob());

    Native::visit('/lanes/job_code')->tap('Land')->assertSee('could not be read: pull to refresh before asking again')
        ->assertDontSee('ask again only if')->assertDontSee('could not be reached');
    expect(landPosts())->toHaveCount(1);
});

it('keeps an action\'s key, shows the Director\'s words and reads the lane again after a 5xx', function () {
    pairJobLandAs();
    $job = [...landableJob(), 'state' => 'running', 'actions' => ['land' => false, 'cancel' => true]];
    Http::fake([DirectorUrl.'/api/v1/client/jobs/job_code/cancel' => Http::response(['error' => 'x', 'code' => 'internal', 'detail' => 'the disk is full'], 500)]);
    fakeLandLane($job);

    $screen = Native::visit('/lanes/job_code');
    $reads = fn (): int => collect(Http::recorded())->filter(fn (array $pair): bool => $pair[0]->method() === 'GET' && str_ends_with($pair[0]->url(), '/jobs/job_code'))->count();
    $before = $reads();
    $screen->call('cancelJob')->assertSee('the disk is full')->assertSee('The cancel may or may not have arrived. Asking again is safe.')->assertDontSee('could not be reached')->call('cancelJob');
    $keys = collect(Http::recorded())->filter(fn (array $pair): bool => str_ends_with($pair[0]->url(), '/cancel'))->map(fn (array $pair): string => $pair[0]->header('Idempotency-Key')[0])->unique();
    expect($reads())->toBe($before + 2)->and($keys)->toHaveCount(1);
});
