<?php

use App\Client\ConnectionStore;
use App\Native\LiveUpdates;
use App\NativeComponents\Connect;
use App\NativeComponents\Conversation;
use App\NativeComponents\Conversations;
use App\NativeComponents\Lane;
use App\NativeComponents\Lanes;
use App\NativeComponents\Locked;
use App\NativeComponents\ProjectBacklog;
use App\NativeComponents\Waiting;
use Carbon\CarbonImmutable;
use ContextStack\DirectorEvents\Events\StreamEvent;
use ContextStack\DirectorEvents\Events\StreamStatus;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Illuminate\Support\Facades\Log;
use Native\Mobile\Events\App\AppBackgrounded;
use Native\Mobile\Events\App\AppForegrounded;
use Native\Mobile\Testing\Native;

const LiveEventsUrl = DirectorUrl.'/api/v1/client/events';

beforeEach(function () {
    isolateDevice();
});

/**
 * How many requests went to a Client API path (query ignored).
 */
function liveSentTo(string $path): int
{
    return Http::recorded(fn (Request $request) => strtok($request->url(), '?') === DirectorUrl.'/api/v1/client/'.$path)->count();
}

/**
 * @param  array<string, mixed>  $record
 * @return array{name: string, data: array<string, mixed>}
 */
function liveChange(string $kind, string $id, array $record = []): array
{
    return ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'change', 'data' => ['kind' => $kind, 'id' => $id, 'revision' => 50, 'record' => $record]];
}

function liveFakeLanes(): void
{
    Http::fake([
        DirectorUrl.'/api/v1/client/intents?*' => Http::response([
            'intents' => [['intent_id' => 'int_1', 'title' => 'Fix the widget', 'lane' => true, 'meta' => ['repo' => 'contextstack', 'lane' => 'fix']]],
            'jobs' => [['job_id' => 'job_1', 'intent_id' => 'int_1', 'state' => 'running', 'created_at' => '2026-11-30T10:00:00Z']],
        ]),
    ]);
    pairDevice();
}

function liveFakeLane(): void
{
    $job = ['job_id' => 'job_1', 'intent_id' => 'int_1', 'state' => 'running', 'created_at' => '2026-11-30T10:00:00Z', 'actions' => []];
    Http::fake([
        DirectorUrl.'/api/v1/client/jobs/job_1' => Http::response($job),
        DirectorUrl.'/api/v1/client/intents/int_1' => Http::response(['intent' => ['intent_id' => 'int_1', 'title' => 'Fix the widget'],
            'jobs' => [$job], 'runs' => []]),
    ]);
    pairDevice();
}

function liveFakeConversation(): void
{
    $conversation = ['conversation_id' => 'conv_1', 'title' => 'Plan', 'state' => 'idle', 'revision' => 7, 'actions' => []];
    Http::fake([
        DirectorUrl.'/api/v1/client/conversations/conv_1/thread' => Http::response(['conversation' => $conversation, 'turns' => []]),
        DirectorUrl.'/api/v1/client/conversations/conv_1' => Http::response(['conversation' => $conversation]),
    ]);
    pairDevice();
}

it('follows the stream at the paired URL with the token only in the start call, never in the URL', function () {
    liveFakeLanes();

    Native::test(Lanes::class);

    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 1)
        ->assertCalled('DirectorEvents.Start', fn (array $params) => $params === ['url' => LiveEventsUrl, 'token' => 'csd_test_token', 'stream' => app(LiveUpdates::class)->stream()]);
});

it('starts the stream once for the launch, not on every screen', function () {
    liveFakeLanes();
    Http::fake([DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []])]);

    Native::test(Lanes::class);
    Native::test(Conversations::class);

    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 1);
});

it('starts nothing while the device is not paired', function () {
    Native::test(Connect::class);
    Native::test(Lanes::class)->assertReplacedWith('/connect');
    app(LiveUpdates::class)->follow();

    Native::fakeBridge()->assertNotCalled('DirectorEvents.Start');
});

it('stops the stream when the device forgets its Director', function () {
    liveFakeLanes();

    Native::test(Lanes::class)->call('forgetDirector')->assertReplacedWith('/connect');

    Native::fakeBridge()->assertCalled('DirectorEvents.Stop');
    app(LiveUpdates::class)->follow();
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 1);
});

it('drops the stream when the device is forgotten from the lock screen, also after coming back while locked', function (bool $foregrounded) {
    liveFakeLanes();
    lockApp();
    app(LiveUpdates::class)->follow();
    if ($foregrounded) {
        event(new AppBackgrounded);
        event(new AppForegrounded(secondsAway: 3600));
    }
    $bridge = Native::fakeBridge();
    $starts = count($bridge->callsTo('DirectorEvents.Start'));
    $stops = count($bridge->callsTo('DirectorEvents.Stop'));

    Native::test(Locked::class)->call('forget')->assertReplacedWith('/connect');
    expect(count($bridge->callsTo('DirectorEvents.Stop')))->toBe($stops + 1);

    // Nothing brings the old URL and token back.
    event(new AppForegrounded(secondsAway: 5));
    Native::test(Connect::class);
    expect(count($bridge->callsTo('DirectorEvents.Start')))->toBe($starts);
})->with(['at launch' => [false], 'foregrounded while locked' => [true]]);

it('follows only the new credential after pairing again, whichever screen saved it', function () {
    liveFakeLanes();
    app(LiveUpdates::class)->follow();

    app(ConnectionStore::class)->saveDevice('https://other.example.test', 'csd_new_token', 'cred_new', 'iPad', 'inst_other');

    $bridge = Native::fakeBridge();
    $bridge->assertCallOrder(['DirectorEvents.Start', 'DirectorEvents.Stop', 'DirectorEvents.Start']);
    $starts = $bridge->callsTo('DirectorEvents.Start');
    expect($starts)->toHaveCount(2)
        ->and(end($starts)['params'])->toBe(['url' => 'https://other.example.test/api/v1/client/events', 'token' => 'csd_new_token', 'stream' => app(LiveUpdates::class)->stream()])
        ->and($starts[0]['params']['stream'])->not->toBe(end($starts)['params']['stream']);
});

it('follows again after pairing anew with a credential the Director had refused', function () {
    liveFakeLanes();
    app(LiveUpdates::class)->follow();
    app(LiveUpdates::class)->stop(refused: true);
    app(LiveUpdates::class)->follow();
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 1);

    app(ConnectionStore::class)->saveDevice(DirectorUrl, 'csd_new_token', 'cred_new', 'iPad', 'inst_fixture');
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 2);
});

it('stops on a 401 and does not follow again for the refused credential', function () {
    Http::fake([DirectorUrl.'/api/v1/client/intents?*' => Http::response(['error' => 'Unauthorized', 'code' => 'unauthorized'], 401)]);
    pairDevice();

    Native::test(Lanes::class)->assertSet('signedOut', true);

    // Followed on pairing, stopped by the 401, and not started again for that credential.
    Native::fakeBridge()->assertCallOrder(['DirectorEvents.Start', 'DirectorEvents.Stop']);
    app(LiveUpdates::class)->follow();
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 1);
});

it('stops when the stream itself is refused, and starts again after an authorization change', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'ended', 'reason' => 'authorization_changed']);
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 2);

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'ended', 'reason' => 'unauthorized']);
    app(LiveUpdates::class)->follow();
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 2);
});

it('stops in the background and follows again on return', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);

    $screen->emitNative(AppBackgrounded::class);
    Native::fakeBridge()->assertCalled('DirectorEvents.Stop');

    $screen->emitNative(AppForegrounded::class, ['secondsAway' => 5]);
    Native::fakeBridge()->assertCalledTimes('DirectorEvents.Start', 2);
});

it('refetches on hello, the start of the reconnect order', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);
    $before = liveSentTo('intents');

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live']);
    expect(liveSentTo('intents'))->toBe($before + 1)->and(app(LiveUpdates::class)->live())->toBeTrue();

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'dropped', 'retryMs' => 2000]);
    expect(liveSentTo('intents'))->toBe($before + 1)->and(app(LiveUpdates::class)->live())->toBeFalse();
});

it('does not refetch on a hello that replays what was missed, and does on a fresh one', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);
    $before = liveSentTo('intents');

    // The first hello of a start always refetches: what came while PHP was not listening moved the cursor only.
    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live', 'reason' => 'replay']);
    expect(liveSentTo('intents'))->toBe($before + 1);
    $before++;

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live', 'reason' => 'replay']);
    expect(liveSentTo('intents'))->toBe($before)->and(app(LiveUpdates::class)->live())->toBeTrue();

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live', 'reason' => 'fresh']);
    expect(liveSentTo('intents'))->toBe($before + 1);
});

it('refreshes Lanes for lane intents and jobs of shown lanes only', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);
    $before = liveSentTo('intents');

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_9', ['intent_id' => 'int_other']));
    $screen->emitNative(StreamEvent::class, liveChange('intent', 'int_other', ['lane' => false]));
    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_1'));
    expect(liveSentTo('intents'))->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_1', ['intent_id' => 'int_1']));
    $screen->emitNative(StreamEvent::class, liveChange('intent', 'int_new', ['lane' => true]));
    expect(liveSentTo('intents'))->toBe($before + 2);
});

it('refreshes Conversations for conversation changes only', function () {
    Http::fake([DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []])]);
    pairDevice();
    $screen = Native::test(Conversations::class);
    $before = liveSentTo('conversations');

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_1'));
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_1', 'job_id' => 'job_1']]);
    expect(liveSentTo('conversations'))->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_1'));
    expect(liveSentTo('conversations'))->toBe($before + 1);
});

it('refreshes Waiting for approvals, attention and land requests', function () {
    Http::fake([
        DirectorUrl.'/api/v1/client/action-approvals?*' => Http::response(['action_approvals' => []]),
        DirectorUrl.'/api/v1/client/conversations?*' => Http::response(['conversations' => []]),
    ]);
    pairDevice();
    $screen = Native::test(Waiting::class);
    $before = liveSentTo('action-approvals');

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_1'));
    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_1', ['attention' => null]));
    expect(liveSentTo('action-approvals'))->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('action_approval', 'aa_1'));
    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_1', ['attention' => ['question' => 'Go?']]));
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'land_request.updated', 'data' => ['id' => 'lr_1', 'job_id' => 'job_1', 'stage' => 'waiting_on_owner']]);
    expect(liveSentTo('action-approvals'))->toBe($before + 3);
});

it('refreshes a Lane for its own job, runs, land request and output, and ignores other lanes', function () {
    liveFakeLane();
    CarbonImmutable::setTestNow('2026-11-30 10:00:00');
    $screen = Native::test(Lane::class, ['id' => 'job_1']);
    $before = liveSentTo('jobs/job_1');

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_2', ['intent_id' => 'int_2']));
    $screen->emitNative(StreamEvent::class, liveChange('run', 'run_9', ['job_id' => 'job_2']));
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'land_request.updated', 'data' => ['id' => 'lr_9', 'job_id' => 'job_2']]);
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_9', 'job_id' => 'job_2', 'seq' => 1]]);
    expect(liveSentTo('jobs/job_1'))->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_1', ['intent_id' => 'int_1']));
    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_3', ['intent_id' => 'int_1'])); // a new attempt
    $screen->emitNative(StreamEvent::class, liveChange('run', 'run_1', ['job_id' => 'job_1']));
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'land_request.updated', 'data' => ['id' => 'lr_1', 'job_id' => 'job_1']]);
    expect(liveSentTo('jobs/job_1'))->toBe($before + 4);

    // Live output: one refetch, then none until RunEventSeconds have passed.
    CarbonImmutable::setTestNow('2026-11-30 10:01:00');
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_1', 'job_id' => 'job_1', 'seq' => 1]]);
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_1', 'job_id' => 'job_1', 'seq' => 2]]);
    expect(liveSentTo('jobs/job_1'))->toBe($before + 5);
    CarbonImmutable::setTestNow('2026-11-30 10:01:06');
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_1', 'job_id' => 'job_1', 'seq' => 3]]);
    expect(liveSentTo('jobs/job_1'))->toBe($before + 6);
});

it('reads the whole thread for its own conversation, turns and output, and ignores other conversations', function () {
    liveFakeConversation();
    $screen = Native::test(Conversation::class, ['id' => 'conv_1']);
    $before = liveSentTo('conversations/conv_1/thread');

    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_2'));
    $screen->emitNative(StreamEvent::class, liveChange('turn', 'turn_9', ['conversation_id' => 'conv_2']));
    $screen->emitNative(StreamEvent::class, ['stream' => app(LiveUpdates::class)->stream(), 'name' => 'run_event', 'data' => ['run_id' => 'run_9', 'conversation_id' => 'conv_2']]);
    expect(liveSentTo('conversations/conv_1/thread'))->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('turn', 'turn_1', ['conversation_id' => 'conv_1']));
    $screen->emitNative(StreamEvent::class, liveChange('conversation', 'conv_1'));
    expect(liveSentTo('conversations/conv_1/thread'))->toBe($before + 2);
});

it('refreshes a project backlog for its own items only', function () {
    Http::fake([
        DirectorUrl.'/api/v1/client/projects/proj_1/backlog*' => Http::response(['items' => []]),
        DirectorUrl.'/api/v1/client/projects/proj_1' => Http::response(['project' => ['project_id' => 'proj_1', 'name' => 'ContextStack']]),
    ]);
    pairDevice();
    $screen = Native::test(ProjectBacklog::class, ['id' => 'proj_1']);
    $count = fn (): int => Http::recorded(fn (Request $request) => str_contains($request->url(), '/projects/proj_1/backlog'))->count();
    $before = $count();

    $screen->emitNative(StreamEvent::class, liveChange('backlog_item', 'item_9', ['project_id' => 'proj_2']));
    expect($count())->toBe($before);

    $screen->emitNative(StreamEvent::class, liveChange('backlog_item', 'item_1', ['project_id' => 'proj_1']));
    expect($count())->toBe($before + 1);
});

it('reads me again when this member\'s authorization changes', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class)->call('identity');
    $read = liveSentTo('me');

    $screen->call('identity');
    expect(liveSentTo('me'))->toBe($read);

    $screen->emitNative(StreamEvent::class, liveChange('authorization_changed', 'mem_owner'));
    $screen->call('identity');
    expect(liveSentTo('me'))->toBe($read + 1);
});

it('polls at its own rate while the stream is not live, and once a minute while it is', function () {
    liveFakeLanes();
    CarbonImmutable::setTestNow('2026-11-30 10:00:00');
    $screen = Native::test(Lanes::class);
    $before = liveSentTo('intents');

    $screen->firePoll('poll')->firePoll('poll');
    expect(liveSentTo('intents'))->toBe($before + 2);

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live']); // refetches once
    $screen->firePoll('poll');
    CarbonImmutable::setTestNow('2026-11-30 10:00:50');
    $screen->firePoll('poll');
    expect(liveSentTo('intents'))->toBe($before + 3);

    CarbonImmutable::setTestNow('2026-11-30 10:01:01');
    $screen->firePoll('poll');
    expect(liveSentTo('intents'))->toBe($before + 4);

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'dropped', 'retryMs' => 2000]);
    $screen->firePoll('poll');
    expect(liveSentTo('intents'))->toBe($before + 5);
});

it('never puts the token in an event, a log line or any other bridge call', function () {
    $logged = [];
    Log::listen(function ($message) use (&$logged) {
        $logged[] = $message->message.' '.json_encode($message->context);
    });
    liveFakeLanes();
    $screen = Native::test(Lanes::class);

    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'live']);
    $screen->emitNative(StreamEvent::class, liveChange('job', 'job_1', ['intent_id' => 'int_1']));
    $screen->emitNative(StreamStatus::class, ['stream' => app(LiveUpdates::class)->stream(), 'status' => 'ended', 'reason' => 'authorization_changed']);
    $screen->emitNative(AppBackgrounded::class);

    expect(implode("\n", $logged))->not->toContain('csd_test_token');
    foreach (Native::fakeBridge()->callsTo('DirectorEvents.Start') as $call) {
        expect($call['params']['url'])->toBe(LiveEventsUrl)->not->toContain('csd_test_token');
    }
    $others = array_filter(Native::fakeBridge()->callsTo('DirectorEvents.Stop'), fn (array $call) => str_contains((string) json_encode($call), 'csd_test_token'));
    expect($others)->toBe([])
        ->and(get_class_vars(StreamEvent::class))->toHaveKeys(['name', 'data'])->not->toHaveKey('token')
        ->and(get_class_vars(StreamStatus::class))->not->toHaveKey('token');
});

it('drops what an earlier stream said once this device has paired again', function (array $late) {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);
    $old = app(LiveUpdates::class)->stream();
    app(ConnectionStore::class)->saveDevice(DirectorUrl, 'csd_new_token', 'cred_new', 'iPad', 'inst_fixture');
    $reads = liveSentTo('intents');
    $starts = count(Native::fakeBridge()->callsTo('DirectorEvents.Start'));

    $screen->emitNative(isset($late['status']) ? StreamStatus::class : StreamEvent::class, [...$late, 'stream' => $old]);

    expect(liveSentTo('intents'))->toBe($reads)
        ->and(app(LiveUpdates::class)->status())->toBe('off')
        ->and(count(Native::fakeBridge()->callsTo('DirectorEvents.Start')))->toBe($starts);
    // The new credential is not refused: after a stop it is followed again.
    app(LiveUpdates::class)->stop();
    app(LiveUpdates::class)->follow();
    expect(count(Native::fakeBridge()->callsTo('DirectorEvents.Start')))->toBe($starts + 1);
})->with([
    'unauthorized' => [['status' => 'ended', 'reason' => 'unauthorized']],
    'revoked' => [['status' => 'ended', 'reason' => 'revoked']],
    'authorization changed' => [['status' => 'ended', 'reason' => 'authorization_changed']],
    'live' => [['status' => 'live', 'reason' => 'fresh']],
    'dropped' => [['status' => 'dropped', 'retryMs' => 2000]],
    'a change' => [['name' => 'change', 'data' => ['kind' => 'job', 'id' => 'job_1', 'revision' => 9, 'record' => ['intent_id' => 'int_1']]]],
    'an authorization change event' => [['name' => 'change', 'data' => ['kind' => 'authorization_changed', 'id' => 'mem_me', 'revision' => 9, 'record' => []]]],
]);

it('takes nothing that names no stream', function () {
    liveFakeLanes();
    $screen = Native::test(Lanes::class);
    $reads = liveSentTo('intents');

    $screen->emitNative(StreamStatus::class, ['status' => 'live', 'reason' => 'fresh']);
    $screen->emitNative(StreamEvent::class, ['name' => 'change', 'data' => ['kind' => 'job', 'id' => 'job_1', 'revision' => 9, 'record' => ['intent_id' => 'int_1']]]);

    expect(liveSentTo('intents'))->toBe($reads)->and(app(LiveUpdates::class)->live())->toBeFalse();
});
