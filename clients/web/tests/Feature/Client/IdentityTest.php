<?php

use App\Client\Connection;
use App\Client\ConnectionStore;
use App\Client\Identity;
use App\Client\InviteLink;
use App\Http\Controllers\Client\EventStreamController;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;

beforeEach(fn () => connectClientWeb());

it('grants nothing to a me without capabilities, and says once that the Director is too old', function () {
    meOnDirector(['credential_id' => 'cred_local', 'owner' => true]);
    Http::fake([director('intents?*') => Http::response(['intents' => [], 'jobs' => []])]);
    fakeDirectorBackground();

    $identity = app(Identity::class);
    expect($identity->tooOld())->toBeTrue()
        ->and($identity->can('manage_members'))->toBeFalse()
        ->and($identity->can('start_work'))->toBeFalse()
        ->and($identity->role())->toBeNull();

    $page = $this->get(route('intents.index'))->assertOk()
        ->assertSee('data-test="director-too-old"', false)
        ->assertDontSee('New task');
    expect(substr_count($page->getContent(), 'This Director is too old for this app. Update it.'))->toBe(1);
});

it('shows no too-old line when me could not be read at all, and no capability-gated control either', function () {
    meOnDirector(['unreachable']);
    Http::fake([director('intents?*') => Http::response(['intents' => [], 'jobs' => []])]);
    fakeDirectorBackground();

    expect(app(Identity::class)->tooOld())->toBeFalse()->and(app(Identity::class)->can('start_work'))->toBeFalse();
    $this->get(route('intents.index'))->assertOk()->assertDontSee('data-test="director-too-old"', false)->assertDontSee('New task');
});

it('shows no too-old line for a Director that advertises capabilities', function () {
    Http::fake([director('intents?*') => Http::response(['intents' => [], 'jobs' => []])]);
    fakeDirectorBackground();

    $this->get(route('intents.index'))->assertOk()->assertDontSee('data-test="director-too-old"', false)->assertSee('New task');
});

it('answers capabilities from the Director, not from the role name', function () {
    meOnDirector([...meAs('admin'), 'capabilities' => ['read_work']]);

    $identity = app(Identity::class);

    expect($identity->can('read_work'))->toBeTrue()
        ->and($identity->can('manage_members'))->toBeFalse()
        ->and($identity->role())->toBe('admin')
        ->and($identity->displayName())->toBe('Robin')
        ->and($identity->isMe('mem_me'))->toBeTrue();
});

it('keeps one me answer until it is forgotten', function () {
    meOnDirector(meAs('owner'), meAs('viewer'));
    $identity = app(Identity::class);

    expect($identity->role())->toBe('owner')->and($identity->role())->toBe('owner');
    $identity->forget();
    expect($identity->role())->toBe('viewer');
    expect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/me')))->toHaveCount(2);
});

it('can do nothing once the Director refuses the credential', function () {
    meOnDirector([['error' => 'Unauthorized', 'code' => 'unauthenticated', 'detail' => 'x'], 401]);

    expect(app(Identity::class)->unauthenticated())->toBeTrue()
        ->and(app(Identity::class)->can('read_work'))->toBeFalse();
});

it('hides the page and offers Settings when the Director refuses this device', function () {
    meOnDirector([['error' => 'Unauthorized', 'code' => 'unauthenticated', 'detail' => 'x'], 401]);

    $this->get(route('members'))->assertOk()->assertSeeHtml('data-test="signed-out"')->assertDontSeeHtml('data-test="members-page"');
});

it('shows the Members link only to a role that manages members', function (string $role, bool $shown) {
    meOnDirector(meAs($role));
    Http::fake([
        director('credentials') => Http::response(['credentials' => []]),
    ]);
    fakeDirectorBackground();

    $page = $this->get(route('devices'))->assertOk();
    $shown ? $page->assertSeeHtml('data-test="nav-members"') : $page->assertDontSeeHtml('data-test="nav-members"');
})->with([['owner', true], ['admin', true], ['member', false], ['viewer', false]]);

it('shows the member and role on Connect', function () {
    meOnDirector(meAs('admin'));
    fakeDirectorBackground();

    Livewire::test('pages::client.connect')
        ->assertSee('Signed in as')
        ->assertSee('Robin')
        ->assertSee('Connected as admin')
        ->assertDontSeeHtml('data-test="chief-of-staff"');
});

it('joins with an invite code and keeps the token like a pairing, never showing it', function () {
    unlink(config('client.local_credential'));
    meOnDirector(meAs('member', 'mem_alex', 'Alex'));
    Http::fake([
        'http://other.test/api/v1/invites/accept' => Http::response(['credential_id' => 'cred_new', 'name' => 'office-mac', 'token' => 'csd_invited_token', 'installation' => 'inst_fixture',
            'member' => ['id' => 'mem_alex', 'display_name' => 'Alex'], 'role' => 'member'], 201),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.connect')
        ->set('url', 'http://other.test')
        ->set('inviteCode', 'csi_abc')
        ->set('inviteDevice', 'office-mac')
        ->call('acceptInvite')
        ->assertHasNoErrors()
        ->assertSet('inviteCode', '')
        ->assertSee('Alex')
        ->assertSee('Connected as member')
        ->assertDontSee('csd_invited_token');

    Http::assertSent(fn (Request $request) => $request->url() === 'http://other.test/api/v1/invites/accept'
        && $request->data() === ['code' => 'csi_abc', 'name' => 'office-mac'] && ! $request->hasHeader('Authorization'));
    $connection = app(ConnectionStore::class)->resolve();
    expect($connection->token)->toBe('csd_invited_token')->and($connection->credentialId)->toBe('cred_new')
        ->and(json_decode((string) file_get_contents((string) config('client.settings_path')), true))
        ->toMatchArray(['installation' => 'inst_fixture']);
});

it('refuses a pairing or invite answer that names no installation, and saves nothing', function (string $path, string $method) {
    unlink(config('client.local_credential'));
    Http::fake(['http://other.test/api/v1/'.$path => Http::response(['credential_id' => 'cred_new', 'name' => 'mac', 'token' => 'csd_no_installation',
        'member' => [], 'role' => 'member'], $path === 'pair' ? 200 : 201)]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.connect')->set('url', 'http://other.test')
        ->set($method === 'pair' ? 'code' : 'inviteCode', 'ABCDE-FGHIJ');
    if ($method === 'acceptInvite') {
        $page->set('inviteDevice', 'mac');
    }
    $page->call($method)->assertDontSee('csd_no_installation');

    $settings = (string) config('client.settings_path');
    expect(is_file($settings) ? (string) file_get_contents($settings) : '')->not->toContain('csd_no_installation');
})->with([
    'pair' => ['pair', 'pair'],
    'invite' => ['invites/accept', 'acceptInvite'],
]);

it('takes the Director URL and code from a pasted invite link', function () {
    meOnDirector(meAs('viewer'));
    Http::fake([
        'http://invited.test:8780/api/v1/invites/accept' => Http::response(['credential_id' => 'cred_new', 'name' => 'mac', 'token' => 'csd_t', 'installation' => 'inst_fixture', 'member' => [], 'role' => 'viewer'], 201),
    ]);
    fakeDirectorBackground();

    Livewire::test('pages::client.connect')
        ->set('inviteCode', InviteLink::make('http://invited.test:8780', 'csi_link'))
        ->set('inviteDevice', 'mac')
        ->call('acceptInvite')
        ->assertHasNoErrors()
        ->assertSet('url', 'http://invited.test:8780');

    Http::assertSent(fn (Request $request) => str_ends_with($request->url(), '/invites/accept') && $request['code'] === 'csi_link');
});

it('says plainly when an invite is refused, and saves nothing', function () {
    Http::fake(['http://other.test/api/v1/invites/accept' => Http::response(['error' => 'Forbidden', 'code' => 'invite_refused', 'detail' => 'invite refused'], 403)]);
    fakeDirectorBackground();
    $before = app(ConnectionStore::class)->resolve();

    Livewire::test('pages::client.connect')
        ->set('url', 'http://other.test')
        ->set('inviteCode', 'csi_spent')
        ->set('inviteDevice', 'mac')
        ->call('acceptInvite')
        ->assertSee('That invite was not accepted');

    expect(app(ConnectionStore::class)->resolve())->toEqual($before);
});

it('says how long to wait when invite tries are throttled', function () {
    Http::fake(['http://other.test/api/v1/invites/accept' => Http::response(['error' => 'Too Many Requests', 'code' => 'rate_limited', 'detail' => 'slow down'], 429, ['Retry-After' => '42'])]);
    fakeDirectorBackground();

    Livewire::test('pages::client.connect')
        ->set('url', 'http://other.test')
        ->set('inviteCode', 'csi_x')
        ->set('inviteDevice', 'mac')
        ->call('acceptInvite')
        ->assertSee('Too many tries. Wait 42 seconds');
});

it('forgets who this device is when the stream says authorization_changed or revoked', function () {
    expect(EventStreamController::changesIdentity("id: 9\nevent: change\ndata: {\"kind\":\"authorization_changed\",\"id\":\"mem_me\",\"revision\":9}\n\n"))->toBeTrue()
        ->and(EventStreamController::changesIdentity("event: revoked\ndata: {}\n\n"))->toBeTrue()
        ->and(EventStreamController::changesIdentity("event: change\ndata: {\"kind\":\"job\"}\n\n"))->toBeFalse();
});

it('asks who this device is again after the relayed stream ends', function () {
    meOnDirector(meAs('owner'), meAs('viewer'));
    Http::fake([
        director('events') => Http::response("event: hello\ndata: {\"revision\":1}\n\nevent: change\ndata: {\"kind\":\"authorization_changed\",\"id\":\"mem_me\",\"revision\":2}\n\n"),
    ]);
    fakeDirectorBackground();
    expect(app(Identity::class)->role())->toBe('owner');

    $this->get(route('stream'))->streamedContent();

    expect(app(Identity::class)->role())->toBe('viewer');
});

it('asks an unreachable Director who this device is once per request, however many controls the page draws', function () {
    meOnDirector(['unreachable']);
    Http::fake([director('intents?*') => Http::response(['intents' => [], 'jobs' => []])]);
    fakeDirectorBackground();

    $this->get(route('intents.index'))->assertOk();

    expect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/me')))->toHaveCount(1);
});

it('asks who it is with the connection it keeps the answer for, when another pairs in between', function () {
    connectClientWeb();
    $a = new Connection('http://a.test', 'csd_a', Connection::Device, 'cred_a', 'a', 'inst_a');
    $b = new Connection('http://b.test', 'csd_b', Connection::Device, 'cred_b', 'b', 'inst_b');
    // The device pairs with B right after the first reading.
    $store = Mockery::mock(ConnectionStore::class);
    $store->shouldReceive('resolve')->andReturn($a, $b);
    app()->instance(ConnectionStore::class, $store);
    meAt('http://a.test/api/v1/client/me', fn () => Http::response([...meAs('viewer'), 'credential_id' => 'cred_a']));
    meAt('http://b.test/api/v1/client/me', fn () => Http::response([...meAs('owner'), 'credential_id' => 'cred_b']));

    expect((new Identity($store))->me()['credential_id'])->toBe('cred_a');

    // What was kept for A is A's; B is asked for itself.
    $onlyA = Mockery::mock(ConnectionStore::class);
    $onlyA->shouldReceive('resolve')->andReturn($a);
    expect((new Identity($onlyA))->me()['credential_id'])->toBe('cred_a')
        ->and((new Identity($store))->me()['credential_id'])->toBe('cred_b');
    Http::assertNotSent(fn (Request $request) => str_starts_with($request->url(), 'http://a.test') && $request->header('Authorization') !== ['Bearer csd_a']);
});
