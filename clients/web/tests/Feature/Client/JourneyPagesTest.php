<?php

use App\Client\Bundle;
use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\PairedAgain;
use App\Livewire\KeepsKeys;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Request;
use Illuminate\Http\Client\ResponseSequence;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;

beforeEach(fn () => connectClientWeb());

/**
 * @return array<string, mixed>
 */
function intentRecord(array $over = []): array
{
    return [...['intent_id' => 'int_1', 'title' => 'say hello', 'node' => 'laptop', 'spec' => 'spec.yaml', 'task' => 'tasks/hello',
        'trials' => 1, 'grant' => null, 'meta' => [], 'created_at' => '2026-11-10T10:00:00Z', 'job_ids' => ['job_1'], 'project_id' => null,
        'revision' => 5, 'actions' => ['run_again' => true]], ...$over];
}

/**
 * @return array<string, mixed>
 */
function jobRecord(array $over = []): array
{
    return [...['job_id' => 'job_1', 'intent_id' => 'int_1', 'node' => 'laptop', 'state' => 'accepted', 'created_at' => '2026-11-10T10:00:00Z',
        'accepted_at' => '2026-11-10T10:00:05Z', 'finished_at' => null, 'run_id' => null, 'run_ids' => [], 'cancel' => null,
        'live_run_ids' => [], 'budget' => null, 'revision' => 6], ...$over];
}

/**
 * @return array<string, mixed>
 */
function runRecord(array $over = []): array
{
    return [...['run_id' => 'run_1', 'job_id' => 'job_1', 'intent_id' => 'int_1', 'node' => 'laptop', 'verdict' => 'pass',
        'usage' => ['input_tokens' => 1200, 'output_tokens' => 300, 'est_usd' => 0.0045, 'charged_usd' => 0.0123,
            'source' => ['class' => 'api', 'model' => 'gpt-test']],
        'files' => [['path' => 'transcript.md', 'sha256' => str_repeat('a', 64), 'bytes' => 13], ['path' => 'check.json', 'sha256' => str_repeat('b', 64), 'bytes' => 14]],
        'received_at' => '2026-11-10T10:01:00Z', 'decision' => null, 'events' => 0, 'revision' => 9], ...$over];
}

function fakeIntent(array $jobs, array $runs = [], array $more = []): void
{
    Http::fake([
        director('intents/int_1') => Http::response(['intent' => intentRecord(), 'jobs' => $jobs, 'runs' => $runs]),
        director('usage*') => Http::response(['total' => ['runs' => count($runs), 'charged_usd' => 0.0123, 'kinds' => []]]),
        ...$more,
    ]);
    fakeDirectorBackground();
}

it('submits an intent: uploads the bundle files, lists them, and opens the recorded intent', function () {
    Http::fake([
        director('nodes') => Http::response(['nodes' => [['name' => 'laptop', 'revoked_at' => null]], 'stale_after_seconds' => 300]),
        director('objects/*') => Http::response(['stored' => true]),
        director('intents') => Http::response(['intent' => intentRecord(), 'jobs' => [jobRecord(['state' => 'offered'])], 'runs' => []], 201),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.intent-create')
        ->assertSet('node', 'laptop')
        ->set('title', 'say hello')
        ->set('goal', "Say hello.\n")
        ->set('check', "#!/bin/sh\ntrue\n");
    $key = $page->get('submitKey');

    $page->call('submit')->assertHasNoErrors()->assertRedirect(route('intents.show', 'int_1'));

    Http::assertSent(function (Request $request) use ($key) {
        if ($request->method() !== 'POST' || $request->url() !== director('intents')) {
            return false;
        }
        $files = collect($request['files'])->keyBy('path');

        return $request->hasHeader('Idempotency-Key', $key) && $request['node'] === 'laptop' && $request['spec'] === 'spec.yaml'
            && $request['task'] === 'tasks/hello' && $request['title'] === 'say hello'
            && $files->keys()->sort()->values()->all() === ['prompts/system.md', 'spec.yaml', 'tasks/hello/check', 'tasks/hello/goal.md']
            && $files['tasks/hello/check']['mode'] === 493 && $files['tasks/hello/goal.md']['sha256'] === hash('sha256', "Say hello.\n");
    });
    expect(Http::recorded()->filter(fn (array $pair) => $pair[0]->method() === 'PUT')->count())->toBe(4);
});

it('leaves the check to the Director when the form has none', function () {
    Http::fake([
        director('nodes') => Http::response(['nodes' => [['name' => 'laptop', 'revoked_at' => null]]]),
        director('objects/*') => Http::response(['stored' => true]),
        director('intents') => Http::response(['intent' => intentRecord(), 'jobs' => [jobRecord(['state' => 'offered'])], 'runs' => []], 201),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.intent-create')->set('goal', "Say hello.\n")
        ->call('submit')->assertHasNoErrors()->assertRedirect(route('intents.show', 'int_1'));

    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === director('intents')
        && ! in_array('tasks/hello/check', collect($request['files'])->pluck('path')->all(), true));
});

it('keeps the key when the answer is lost, so submitting again replays the same request', function () {
    $posts = 0;
    Http::fake(function (Request $request) use (&$posts) {
        if ($request->method() === 'GET') {
            return Http::response(['nodes' => [['name' => 'laptop', 'revoked_at' => null]], 'projects' => []]);
        }
        if ($request->method() === 'PUT') {
            return Http::response(['stored' => true]);
        }
        if (++$posts === 1) {
            throw new ConnectionException('timed out');
        }

        return Http::response(['intent' => intentRecord(), 'jobs' => [], 'runs' => []], 200, ['Idempotent-Replayed' => 'true']);
    });
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.intent-create')->set('goal', 'Say hello.');
    $key = $page->get('submitKey');
    $page->call('submit')->assertSee('Submitting again is safe')->assertSet('submitKey', $key);
    $page->call('submit')->assertRedirect(route('intents.show', 'int_1'));

    $keys = Http::recorded()->filter(fn (array $pair) => $pair[0]->method() === 'POST')->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0]);
    expect($keys->unique()->values()->all())->toBe([$key]);
});

it('shows the recorded intent and takes a new key when the key named a different request', function () {
    Http::fake([
        director('nodes') => Http::response(['nodes' => [['name' => 'laptop', 'revoked_at' => null]]]),
        director('objects/*') => Http::response(['stored' => true]),
        director('intents') => Http::response(['error' => 'Conflict', 'code' => 'idempotency_conflict', 'detail' => 'different request',
            'record' => ['kind' => 'intent', 'id' => 'int_9']], 409),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.intent-create')->set('goal', 'Say hello.');
    $key = $page->get('submitKey');
    $page->call('submit')->assertSee('Open the recorded task')->assertSee(route('intents.show', 'int_9'), false);

    expect($page->get('submitKey'))->not->toBe($key);
});

it('shows the Director\'s reason for an unusable intent', function () {
    Http::fake([
        director('nodes') => Http::response(['nodes' => [['name' => 'laptop', 'revoked_at' => null]]]),
        director('objects/*') => Http::response(['stored' => true]),
        director('intents') => Http::response(['error' => 'Unprocessable', 'code' => 'invalid_request', 'detail' => 'tasks/hello/goal.md is not in the bundle'], 422),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.intent-create')->set('goal', 'x')->call('submit')->assertSee('tasks/hello/goal.md is not in the bundle');
});

it('shows the intent, its job, its runs with usage, and never an estimated price', function () {
    fakeIntent([jobRecord(['state' => 'done', 'run_id' => 'run_1', 'run_ids' => ['run_1']])], [runRecord()]);

    $this->get(route('intents.show', 'int_1'))->assertOk()
        ->assertSee('say hello')->assertSee('run_1')->assertSee('$0.0123 charged')->assertSee('gpt-test')
        ->assertDontSeeText('0.0045')->assertSee('Run again');
});

it('answers 404 for an intent the Director does not know', function () {
    Http::fake([director('intents/nope') => Http::response(['error' => 'Not Found', 'code' => 'not_found', 'detail' => 'no such intent'], 404)]);
    fakeDirectorBackground();

    $this->get(route('intents.show', 'nope'))->assertNotFound();
});

it('applies a change only when it is newer than the record held, and ignores other intents', function () {
    fakeIntent([jobRecord()]);
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);

    $page->call('applyStream', [
        ['kind' => 'job', 'id' => 'job_1', 'revision' => 4, 'record' => jobRecord(['state' => 'offered', 'revision' => 4])],
        ['kind' => 'job', 'id' => 'job_9', 'revision' => 20, 'record' => jobRecord(['job_id' => 'job_9', 'intent_id' => 'int_other', 'revision' => 20])],
    ]);
    expect($page->get('records')['job:job_1']['state'])->toBe('accepted')
        ->and($page->get('records'))->not->toHaveKey('job:job_9');

    $page->call('applyStream', [['kind' => 'job', 'id' => 'job_1', 'revision' => 12, 'record' => jobRecord(['state' => 'done', 'revision' => 12])]]);
    expect($page->get('records')['job:job_1']['state'])->toBe('done');
});

it('catches up a run\'s live output, then appends stream events above the last seq, until the result replaces it', function () {
    $live = jobRecord(['live_run_ids' => ['run_1'], 'revision' => 7]);
    fakeIntent([$live], [], [
        director('runs/run_1/events*') => Http::response(['run_id' => 'run_1', 'finished' => false, 'confirmed' => 2,
            'events' => [['seq' => 1, 'kind' => 'delta', 'partial' => true, 'payload' => ['text' => 'Hel']], ['seq' => 2, 'kind' => 'delta', 'partial' => true, 'payload' => ['text' => 'lo']]]]),
    ]);

    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1'])->assertSee('Hello');

    $page->call('applyStream', [], [
        ['run_id' => 'run_1', 'job_id' => 'job_1', 'seq' => 2, 'kind' => 'delta', 'payload' => ['text' => 'lo']],
        ['run_id' => 'run_1', 'job_id' => 'job_1', 'seq' => 3, 'kind' => 'delta', 'payload' => ['text' => ', world']],
        ['run_id' => 'run_x', 'job_id' => 'job_other', 'seq' => 1, 'kind' => 'delta', 'payload' => ['text' => 'not ours']],
    ])->assertSee('Hello, world')->assertDontSee('not ours');

    $page->call('applyStream', [['kind' => 'run', 'id' => 'run_1', 'revision' => 30, 'record' => runRecord(['revision' => 30])]])
        ->assertSee('The run is reported; its evidence is the result.')->assertDontSee('Hello, world');
});

it('requests cancel with a key and shows it as stopping until the node reports an outcome', function () {
    $requested = ['cancel_id' => 'can_1', 'job_id' => 'job_1', 'state' => 'requested', 'outcome' => null,
        'pending' => true, 'detail' => 'waiting for the node to pick it up', 'revision' => 20];
    Http::fake([
        director('intents/int_1') => Http::sequence()
            ->push(['intent' => intentRecord(), 'jobs' => [jobRecord()], 'runs' => []])
            ->push(['intent' => intentRecord(), 'jobs' => [jobRecord(['cancel' => ['cancel_id' => 'can_1', 'state' => 'requested', 'outcome' => null], 'revision' => 20])], 'runs' => []]),
        director('usage*') => Http::response(['total' => ['runs' => 0, 'kinds' => []]]),
        director('jobs/job_1/cancel') => Http::response($requested, 202),
        director('cancels/can_1') => Http::response($requested),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);

    $page->set('cancelReasons.job_1', 'wrong task')->call('requestCancel', 'job_1')
        ->assertSee('stopping')->assertSee('waiting for the node to pick it up');
    Http::assertSent(fn (Request $request) => $request->url() === director('jobs/job_1/cancel')
        && $request->hasHeader('Idempotency-Key') && $request['reason'] === 'wrong task');

    $page->call('applyStream', [['kind' => 'cancel', 'id' => 'can_1', 'revision' => 25, 'record' => ['cancel_id' => 'can_1', 'job_id' => 'job_1',
        'state' => 'applied', 'outcome' => 'stopped', 'detail' => 'stopped by the runner', 'revision' => 25]]])
        ->assertSee('stopped by the runner')->assertDontSee('stopping (');
});

it('says so when a cancel reaches a job that is already over', function () {
    fakeIntent([jobRecord()], [], [
        director('jobs/job_1/cancel') => Http::response(['error' => 'Conflict', 'code' => 'job_finished', 'detail' => 'the job is done'], 409),
    ]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('requestCancel', 'job_1')
        ->assertSee('The job is already over; there is nothing to cancel.');
});

it('runs a finished job again by naming it, under a new key', function () {
    fakeIntent([jobRecord(['state' => 'done'])], [], [
        director('intents') => Http::response(['intent' => intentRecord(['intent_id' => 'int_2']), 'jobs' => [], 'runs' => []], 201),
    ]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('runAgain', 'job_1')->assertRedirect(route('intents.show', 'int_2'));

    Http::assertSent(fn (Request $request) => $request->url() === director('intents') && $request['from_job'] === 'job_1'
        && $request['node'] === 'laptop' && ! isset($request['files']) && $request->hasHeader('Idempotency-Key'));
});

it('runs again by naming the job when its bundle has a check', function () {
    $files = [['path' => 'spec.yaml', 'sha256' => str_repeat('a', 64), 'mode' => 420], ['path' => 'tasks/hello/check', 'sha256' => str_repeat('c', 64), 'mode' => 493],
        ['path' => 'tasks/hello/goal.md', 'sha256' => str_repeat('b', 64), 'mode' => 420]];
    fakeIntent([jobRecord(['state' => 'done', 'files' => $files])], [], [
        director('intents') => Http::response(['intent' => intentRecord(['intent_id' => 'int_2']), 'jobs' => [], 'runs' => []], 201),
    ]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('runAgain', 'job_1')->assertRedirect(route('intents.show', 'int_2'));

    Http::assertSent(fn (Request $request) => $request->url() === director('intents') && $request['from_job'] === 'job_1' && ! isset($request['files']));
    expect(session('notice'))->toBeNull();
});

it('offers Run again only when the intent\'s actions.run_again is true, and sends nothing otherwise', function (?array $actions, bool $shown) {
    $intent = intentRecord();
    if ($actions === null) {
        unset($intent['actions']);
    } else {
        $intent['actions'] = $actions;
    }
    fakeIntent([jobRecord(['state' => 'done'])], [], [director('intents/int_1') => Http::response(['intent' => $intent, 'jobs' => [jobRecord(['state' => 'done'])], 'runs' => []])]);

    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);
    $shown ? $page->assertSeeHtml('data-test="run-again"') : $page->assertDontSeeHtml('data-test="run-again"');
    if (! $shown) {
        $page->call('runAgain', 'job_1')->assertNoRedirect();
        Http::assertNotSent(fn (Request $request) => $request->method() === 'POST');
    }
})->with([
    'no actions' => [null, false],
    'false' => [['control' => true, 'run_again' => false], false],
    'true' => [['run_again' => true], true],
]);

it('says so when the Director added the "no check" check to an old bundle it runs again', function () {
    fakeIntent([jobRecord(['state' => 'error'])], [], [
        director('intents') => Http::response(['intent' => intentRecord(['intent_id' => 'int_2']),
            'jobs' => [jobRecord(['job_id' => 'job_2', 'intent_id' => 'int_2', 'state' => 'offered', 'meta' => ['check_added' => 'none']])], 'runs' => []], 201),
    ]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('runAgain', 'job_1')->assertRedirect(route('intents.show', 'int_2'));

    // Only the job is named: the Director patches the bundle, not the app.
    Http::assertSent(fn (Request $request) => $request->url() === director('intents') && $request['from_job'] === 'job_1' && ! isset($request['files']));
    Http::assertNotSent(fn (Request $request) => str_contains($request->url(), 'objects/'));
    expect(session('notice'))->toContain('no check');
});

it('shows a run\'s evidence and usage, and approves its result with a key, showing the receipt', function () {
    Http::fake([
        director('runs/run_1') => Http::sequence()->push(runRecord())
            ->push(runRecord(['decision' => ['decision_id' => 'dec_1', 'decision' => 'approve', 'decided_at' => '2026-11-10T10:02:00Z'], 'revision' => 40])),
        director('runs/run_1/files/transcript.md') => Http::response("# transcript\n<script>x</script>", 200, ['Content-Type' => 'text/plain; charset=utf-8']),
        director('runs/run_1/decision') => Http::response(['decision_id' => 'dec_1', 'run_id' => 'run_1', 'decision' => 'approve', 'note' => 'looks right',
            'decided_by' => 'cred_local', 'decided_by_name' => 'local', 'decided_at' => '2026-11-10T10:02:00Z', 'revision' => 40,
            'scope' => 'run_result', 'authorises' => []], 201),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.run', ['run' => 'run_1'])
        ->assertSee('transcript.md')->assertSee('1,200')->assertSee('$0.0123')->assertDontSeeText('0.0045');
    $page->call('showFile', 'transcript.md')->assertSee('&lt;script&gt;x&lt;/script&gt;', false);

    $key = $page->get('decisionKey');
    $page->set('note', 'looks right')->call('approve')
        ->assertSee('Approved')->assertSee('dec_1')->assertSee('It authorises nothing further');
    Http::assertSent(fn (Request $request) => $request->method() === 'POST' && $request->url() === director('runs/run_1/decision')
        && $request->hasHeader('Idempotency-Key', $key) && $request['decision'] === 'approve' && $request['note'] === 'looks right');
});

it('shows the decision on record when the run was already decided from another device', function () {
    Http::fake([
        director('runs/run_1') => Http::response(runRecord()),
        director('runs/run_1/decision') => Http::response(['error' => 'Conflict', 'code' => 'already_decided', 'detail' => 'decided',
            'decision' => ['decision_id' => 'dec_7', 'decision' => 'reject', 'decided_by_name' => 'phone', 'decided_at' => '2026-11-10T10:03:00Z', 'authorises' => []]], 409),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.run', ['run' => 'run_1'])->call('approve')
        ->assertSee('already decided')->assertSee('Rejected')->assertSee('dec_7')->assertSee('phone');
});

it('refuses to show a file the run does not list', function () {
    Http::fake([director('runs/run_1') => Http::response(runRecord())]);
    fakeDirectorBackground();

    Livewire::test('pages::client.run', ['run' => 'run_1'])->call('showFile', '../secret')->assertStatus(404);
});

it('lists the fleet, showing a node never heard from as stale, never stopped', function () {
    Http::fake([director('nodes') => Http::response(['stale_after_seconds' => 300, 'nodes' => [
        ['name' => 'laptop', 'stale' => false, 'listening' => true, 'protocol' => 2, 'open_jobs' => 1, 'last_seen_at' => '2026-11-10T10:00:00Z', 'status' => null, 'revoked_at' => null, 'revision' => 3],
        ['name' => 'workstation', 'stale' => true, 'listening' => false, 'protocol' => null, 'open_jobs' => 0, 'last_seen_at' => null, 'status' => null, 'revoked_at' => null, 'revision' => 2],
    ]])]);
    fakeDirectorBackground();

    $this->get(route('fleet'))->assertOk()->assertSee('listening')->assertSee('stale')->assertDontSee('stopped');
});

it('reads only the Director, never this app\'s database', function () {
    fakeIntent([jobRecord(['state' => 'done'])], [runRecord()], [
        director('intents?*') => Http::response(['intents' => [intentRecord()], 'jobs' => [jobRecord()]]),
        director('runs/run_1') => Http::response(runRecord()),
        director('nodes') => Http::response(['nodes' => []]),
    ]);
    // No database is configured (phpunit.xml names a connection that does not exist), so any read of one fails.

    foreach ([route('intents.index'), route('intents.show', 'int_1'), route('runs.show', 'run_1'), route('fleet'), route('intents.create'), route('connect')] as $url) {
        $this->get($url)->assertOk();
    }
});

it('makes a fresh key for every user action', function () {
    expect(DirectorClient::newKey())->toMatch('/^[A-Za-z0-9.:_-]{1,128}$/')->not->toBe(DirectorClient::newKey());
});

it('offers Approve and Reject on a run only when its actions.decide says so, whatever the role', function (?array $actions, bool $shown) {
    meOnDirector(meAs('owner'));
    Http::fake([director('runs/run_1') => Http::response(runRecord($actions === null ? [] : ['actions' => $actions]))]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.run', ['run' => 'run_1'])->assertSeeHtml('data-test="decision"');
    $shown ? $page->assertSee('Reject') : $page->assertDontSee('Reject');
})->with([
    'decide true' => [['decide' => true], true],
    'decide false' => [['decide' => false], false],
    'no actions' => [null, false],
]);

it('offers Request cancel on a running job only when its actions.cancel says so', function (?array $actions, bool $shown) {
    fakeIntent([jobRecord($actions === null ? [] : ['actions' => $actions])]);

    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);
    $shown ? $page->assertSee('Request cancel') : $page->assertDontSee('Request cancel');
})->with([
    'cancel true' => [['cancel' => true], true],
    'cancel false' => [['cancel' => false], false],
    'no actions' => [null, false],
]);

it('keeps a literal 0 as a reason', function () {
    fakeIntent([jobRecord()], [], [director('jobs/job_1/cancel') => Http::response('Bad Gateway', 502)]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->set('cancelReasons.job_1', '0')->call('requestCancel', 'job_1');
    Http::assertSent(fn (Request $request) => str_ends_with($request->url(), '/cancel') && $request->body() === '{"reason":"0"}');
});

/**
 * Cancel job_1 once for each reason, in order: the Director answers with $answers, in order. Returns each request's
 * reason and key.
 *
 * @param  list<string>  $reasons
 * @return list<array{string, string}>
 */
function cancelsWith(array $reasons, ResponseSequence $answers): array
{
    fakeIntent([jobRecord(['state' => 'running'])], [], [director('jobs/job_1/cancel') => $answers]);
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);
    foreach ($reasons as $reason) {
        $page->set('cancelReasons.job_1', $reason)->call('requestCancel', 'job_1');
    }
    $GLOBALS['cs_test_page'] = $page;

    return array_values(collect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/job_1/cancel')))
        ->map(fn (array $pair): array => [(string) json_decode($pair[0]->body(), true)['reason'], $pair[0]->header('Idempotency-Key')[0]])->all());
}

function refusal(): array
{
    return [['error' => 'x', 'code' => 'forbidden', 'detail' => 'no'], 403];
}

it('replays A after A was lost and eight other requests were refused', function () {
    $answers = Http::sequence()->push('Bad Gateway', 502);
    foreach (range(1, 8) as $n) {
        $answers->push(...refusal());
    }
    $sent = cancelsWith(['a', 'r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7', 'r8', 'a'], $answers->push(['cancel_id' => 'can_1', 'revision' => 1], 200));

    expect($sent)->toHaveCount(10)->and($sent[9])->toBe($sent[0])->and(array_unique(array_column($sent, 1)))->toHaveCount(9);
});

it('sends no new request while eight answers are lost, still replays them, and makes room once one is answered', function (string $answer) {
    $answers = Http::sequence();
    foreach (range(1, 8) as $n) {
        $answers->push('Bad Gateway', 502);
    }
    $answer === 'refused' ? $answers->push(...refusal()) : $answers->push(['cancel_id' => 'can_1', 'revision' => 1], 200);
    $sent = cancelsWith(['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7', 'r8', 'new', 'r3', 'new'], $answers->whenEmpty(Http::response(['cancel_id' => 'can_2', 'revision' => 2], 200)));

    // The first "new" is not sent; r3 replays; then "new" goes out under a key of its own.
    expect(array_column($sent, 0))->toBe(['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7', 'r8', 'r3', 'new'])
        ->and($sent[8])->toBe($sent[2])->and(array_unique(array_column($sent, 1)))->toHaveCount(9);
})->with(['answered', 'refused']);

it('says what to do when it sends nothing because eight answers are lost', function () {
    $answers = Http::sequence();
    foreach (range(1, 8) as $n) {
        $answers->push('Bad Gateway', 502);
    }
    cancelsWith(['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7', 'r8', 'new'], $answers);

    $GLOBALS['cs_test_page']->assertSee('Nothing was sent. 8 earlier requests here are still unanswered')->assertSee('Sending one of them again is always safe');
});

it('runs A again under its own key after B was lost', function () {
    fakeIntent([jobRecord(), jobRecord(['job_id' => 'job_2'])], [], [director('intents') => Http::response('Bad Gateway', 502)]);

    Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('runAgain', 'job_1')->call('runAgain', 'job_2')->call('runAgain', 'job_1');

    $keys = collect(Http::recorded(fn (Request $request) => $request->url() === director('intents') && $request->method() === 'POST'))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->values()->all();
    expect($keys)->toHaveCount(3)->and($keys[2])->toBe($keys[0])->and($keys[1])->not->toBe($keys[0]);
});

it('sends nothing held under another pairing, replay or not', function () {
    fakeIntent([jobRecord(['state' => 'running'])], [], [director('jobs/job_1/cancel') => Http::response('Bad Gateway', 502)]);
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('requestCancel', 'job_1');
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_other', 'cred_other', 'mac', 'inst_fixture');
    $page->call('requestCancel', 'job_1')->assertSee('paired again')->call('runAgain', 'job_1')->assertSee('paired again');

    expect(Http::recorded(fn (Request $request) => $request->method() === 'POST'))->toHaveCount(1);
});

it('runs again under the same key when the page never got the answer to its first try', function () {
    fakeIntent([jobRecord()], [], [director('intents') => Http::response(['intent' => intentRecord(['intent_id' => 'int_2']), 'jobs' => []], 201)]);
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);

    // The Director records it, but the Livewire response is lost: the browser still holds the page as it was.
    $lost = clone $page;
    $page->call('runAgain', 'job_1');
    $lost->call('runAgain', 'job_1');

    $keys = collect(Http::recorded(fn (Request $request) => $request->url() === director('intents') && $request->method() === 'POST'))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->values()->all();
    expect($keys)->toHaveCount(2)->and($keys[1])->toBe($keys[0]);
});

it('keeps A\'s key for A when B goes out from a page whose answer to A never arrived', function () {
    fakeIntent([jobRecord(), jobRecord(['job_id' => 'job_2'])], [], [director('intents') => Http::response(['intent' => intentRecord(['intent_id' => 'int_2']), 'jobs' => []], 201)]);
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1']);

    // A goes through, but its Livewire response is lost; the page the browser holds then sends B, and then A again.
    $browser = clone $page;
    $page->call('runAgain', 'job_1');
    $browser->call('runAgain', 'job_2')->call('runAgain', 'job_1');

    $sent = collect(Http::recorded(fn (Request $request) => $request->url() === director('intents') && $request->method() === 'POST'))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->values()->all();
    expect($sent)->toHaveCount(3)->and($sent[2])->toBe($sent[0])->and($sent[1])->not->toBe($sent[0]);
});

it('replays a lost request after the Director moved to another address', function () {
    fakeIntent([jobRecord(['state' => 'running'])], [], [director('jobs/job_1/cancel') => Http::response('Bad Gateway', 502), 'http://moved.example.ts.net/api/v1/client/jobs/job_1/cancel' => Http::response(['cancel_id' => 'can_1', 'revision' => 1], 202),
        'http://moved.example.ts.net/api/v1/client/intents/int_1' => Http::response(['intent' => intentRecord(), 'jobs' => [jobRecord(['state' => 'running'])], 'runs' => []]),
        'http://moved.example.ts.net/*' => Http::response([])]);
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_mac', 'cred_mac', 'mac', 'inst_fixture');
    $page = Livewire::test('pages::client.intent', ['intent' => 'int_1'])->call('requestCancel', 'job_1');
    app(ConnectionStore::class)->saveDevice('http://moved.example.ts.net', 'csd_mac', 'cred_mac', 'mac', 'inst_fixture');
    $page->call('requestCancel', 'job_1')->assertDontSee('paired again');

    $keys = collect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/job_1/cancel')))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->values()->all();
    expect($keys)->toHaveCount(2)->and($keys[1])->toBe($keys[0]);
});

it('sends a continuation\'s message under the same key when the page never got the answer to its switch', function () {
    $failed = turnRecord(['state' => 'error', 'reply' => null, 'message' => 'Switch models for this.',
        'failure' => ['code' => 'rate_limit', 'message' => 'Rate limited.', 'model_switch_may_help' => true, 'retryable' => true]]);
    Http::fake([
        director('models') => Http::response(modelsCatalog()),
        director('conversations/con_1/thread') => Http::response(['conversation' => conversationRecord(['model' => 'local-coder']), 'turns' => [$failed], 'summaries' => []]),
        director('conversations') => Http::response(['conversation' => conversationRecord(['conversation_id' => 'con_2', 'model' => 'codex'])], 201),
        director('conversations/con_2/turns') => Http::response(['turn' => turnRecord()], 201),
    ]);
    fakeDirectorBackground();
    $page = Livewire::test('pages::client.conversation', ['conversation' => 'con_1'])->set('retryModel.trn_1', 'codex');

    $browser = clone $page;
    $page->call('retryTurnWithModel', 'trn_1');
    $browser->call('retryTurnWithModel', 'trn_1');

    $keys = fn (string $url): array => collect(Http::recorded(fn (Request $request) => $request->url() === $url && $request->method() === 'POST'))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->values()->all();
    expect($keys(director('conversations')))->toHaveCount(2)->and(array_unique($keys(director('conversations'))))->toHaveCount(1)
        ->and($keys(director('conversations/con_2/turns')))->toHaveCount(2)->and(array_unique($keys(director('conversations/con_2/turns'))))->toHaveCount(1);
});

/** A page that sends through KeepsKeys, to try what lets a key go. */
function keepingPage(): object
{
    $page = new class
    {
        use KeepsKeys;

        /** @param  array<string, mixed>  $body */
        public function send(array $body, string $for = ''): void
        {
            $this->writeKept(app(DirectorClient::class), 'some/write', $body, $for);
        }

        /** @param  array<string, mixed>  $body */
        public static function of(array $body): string
        {
            return self::fingerprint('some/write', $body);
        }
    };
    $page->mountKeepsKeys();

    return $page;
}

/** @return list<string> the key of each write sent */
function keysSent(): array
{
    return array_values(collect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/some/write')))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->all());
}

it('keeps a lost request\'s key through answers that say nothing of the earlier try', function (Closure $answer) {
    $answers = Http::sequence()->push('Bad Gateway', 502);
    Http::fake([director('some/write') => $answer($answers)->push(['ok' => true], 201)]);
    $page = keepingPage();
    foreach ([1, 2] as $try) {
        try {
            $page->send(['a' => 1]);
        } catch (Throwable) {
        }
    }
    // Still not known: it counts against the limit, and is still offered again.
    expect($page->keptKeys)->toHaveCount(1);
    $page->send(['a' => 1]);

    $keys = keysSent();
    expect($keys)->toHaveCount(3)->and(array_unique($keys))->toHaveCount(1)->and($page->keptKeys)->toBe([]);
})->with([
    'a 401' => [fn ($answers) => $answers->push(['error' => 'x', 'code' => 'unauthorized', 'detail' => 'x'], 401)],
    'an idempotency_conflict' => [fn ($answers) => $answers->push(['error' => 'x', 'code' => 'idempotency_conflict', 'detail' => 'x'], 409)],
    'an answer that is no answer' => [fn ($answers) => $answers->push('<html>Moved</html>', 302)],
    'another lost answer' => [fn ($answers) => $answers->push('', 504)],
]);

it('keeps the key when sending throws something it does not know', function () {
    Http::fake([director('some/write') => fn () => throw new RuntimeException('reading the answer failed')]);
    $page = keepingPage();

    expect(fn () => $page->send(['a' => 1]))->toThrow(RuntimeException::class)->and($page->keptKeys)->toHaveCount(1);
});

it('lets a key go on a refusal of the write itself, and on an answer', function (array $answer) {
    Http::fake([director('some/write') => Http::sequence()->push('Bad Gateway', 502)->push(...$answer)]);
    $page = keepingPage();
    foreach ([1, 2] as $try) {
        try {
            $page->send(['a' => 1]);
        } catch (Throwable) {
        }
    }

    expect($page->keptKeys)->toBe([]);
})->with([
    'answered' => [[['ok' => true], 201]],
    'replayed' => [[['ok' => true], 200]],
    'refused' => [[['error' => 'x', 'code' => 'forbidden', 'detail' => 'x'], 403]],
    'invalid' => [[['error' => 'x', 'code' => 'invalid_request', 'detail' => 'x'], 422]],
]);

it('gives a request the same key until it is answered, another request another, and the same one pressed after its answer a new one', function () {
    Http::fake([director('some/write') => Http::sequence()->push('Bad Gateway', 502)->push(['ok' => true], 201)->push(['ok' => true], 201)->push(['ok' => true], 201)]);
    $page = keepingPage();
    foreach ([['a' => 1], ['a' => 1], ['b' => 1], ['a' => 1]] as $body) {
        try {
            $page->send($body);
        } catch (Throwable) {
        }
    }

    [$lost, $answered, $other, $again] = keysSent();
    expect($answered)->toBe($lost)->and($other)->not->toBe($lost)->and($again)->not->toBe($lost)->and($again)->not->toBe($other);
});

it('takes the same content in another order for the same request, and keeps maps apart from lists', function () {
    $page = keepingPage();
    expect($page::of(['meta' => ['a' => '1', 'b' => ['x' => 1, 'y' => 2]], 'list' => [1, 2]]))->toBe($page::of(['list' => [1, 2], 'meta' => ['b' => ['y' => 2, 'x' => 1], 'a' => '1']]))
        ->and($page::of(['list' => [2, 1]]))->not->toBe($page::of(['list' => [1, 2]]))
        ->and($page::of(['m' => [1 => 'b', 0 => 'a']]))->not->toBe($page::of(['m' => ['a', 'b']]));
});

it('gives the same request made for two purposes two keys', function () {
    Http::fake([director('some/write') => Http::response('Bad Gateway', 502)]);
    $page = keepingPage();
    // Neither is answered, so only what each is for tells them apart.
    foreach (['for one', 'for another'] as $for) {
        try {
            $page->send(['a' => 1], $for);
        } catch (Throwable) {
        }
    }

    expect(array_unique(keysSent()))->toHaveCount(2);
});

it('takes a Director with no installation to prove it for another one at another address', function () {
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_mac', 'cred_mac', 'mac', '');
    $page = keepingPage();
    app(ConnectionStore::class)->saveDevice('http://moved.example.ts.net', 'csd_mac', 'cred_mac', 'mac', '');

    expect(fn () => $page->send(['a' => 1]))->toThrow(PairedAgain::class);
});
