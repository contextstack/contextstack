<?php

use App\Client\ConnectionStore;
use App\Client\TailscaleAddress;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;

beforeEach(fn () => connectClientWeb());

/**
 * @return array<string, mixed>
 */
function deviceCredential(array $over = []): array
{
    return [...['id' => 'cred_ipad', 'kind' => 'device', 'name' => 'ipad', 'created_at' => '2026-11-21T10:00:00Z',
        'last_used_at' => null, 'revoked_at' => null, 'conversation_id' => null, 'intent_id' => null, 'node' => null, 'actions' => ['revoke' => true]], ...$over];
}

it('lists paired devices and leaves out the local and lead credentials', function () {
    Http::fake([director('credentials') => Http::response(['credentials' => [
        deviceCredential(),
        ['id' => 'cred_local', 'kind' => 'local', 'name' => 'local', 'created_at' => '2026-11-01T00:00:00Z'],
        ['id' => 'cred_lead', 'kind' => 'lead', 'name' => 'lead-x', 'created_at' => '2026-11-02T00:00:00Z'],
    ]])]);

    Livewire::test('pages::client.devices')
        ->assertSee('ipad')
        ->assertSee('Revoke')
        ->assertDontSee('lead-x');
});

it('issues a pairing code and shows it with the address to type', function () {
    Http::fake([
        director('credentials') => Http::response(['credentials' => []]),
        director('pairings') => Http::response(['code' => 'K7QM-2XPA', 'name' => 'ipad', 'expires_at' => '2026-11-21T10:10:00Z']),
    ]);

    Livewire::test('pages::client.devices')
        ->set('name', 'ipad')
        ->call('pair')
        ->assertSee('K7QM-2XPA')
        ->assertSee('http://director.test')
        ->assertSeeHtml('data-test="pairing-qr"')
        ->assertSeeHtml('<svg');

    Http::assertSent(fn (Request $request) => $request->url() === director('pairings') && $request['name'] === 'ipad' && $request->hasHeader('Idempotency-Key'));
});

it('offers this machine\'s Tailscale address when the Director is on loopback', function () {
    config(['client.director_url' => 'http://127.0.0.1:8780']);
    app()->instance(TailscaleAddress::class, new class extends TailscaleAddress
    {
        public function ipv4(): ?string
        {
            return '192.0.2.7';
        }
    });
    Http::fake([
        'http://127.0.0.1:8780/api/v1/client/credentials' => Http::response(['credentials' => []]),
        'http://127.0.0.1:8780/api/v1/client/pairings' => Http::response(['code' => 'ABCD-EFGH', 'name' => 'ipad', 'expires_at' => '2026-11-21T10:10:00Z']),
    ]);

    Livewire::test('pages::client.devices')->set('name', 'ipad')->call('pair')->assertSee('http://192.0.2.7:8780');
});

it('refuses a device name the Director would refuse', function () {
    Http::fake([director('credentials') => Http::response(['credentials' => []])]);

    Livewire::test('pages::client.devices')->set('name', 'my ipad!')->call('pair')->assertHasErrors('name');

    Http::assertNotSent(fn (Request $request) => $request->url() === director('pairings'));
});

it('revokes a paired device', function () {
    Http::fake([
        director('credentials/cred_ipad') => Http::response(['id' => 'cred_ipad', 'revoked' => true]),
        director('credentials') => Http::sequence()
            ->push(['credentials' => [deviceCredential()]])
            ->push(['credentials' => [deviceCredential(['revoked_at' => '2026-11-21T11:00:00Z', 'actions' => ['revoke' => false]])]]),
    ]);

    Livewire::test('pages::client.devices')->call('revoke', 'cred_ipad')->assertSee('Revoked')->assertDontSeeHtml('data-test="revoke"');

    Http::assertSent(fn (Request $request) => $request->method() === 'DELETE' && $request->url() === director('credentials/cred_ipad'));
});

it('lets a paired device manage devices, but not revoke itself, as its own credential\'s actions.revoke says', function () {
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_paired', 'cred_laptop', 'laptop', 'inst_fixture');
    Http::fake([director('credentials') => Http::response(['credentials' => [deviceCredential(), deviceCredential(['id' => 'cred_laptop', 'name' => 'laptop', 'actions' => ['revoke' => false]])]])]);

    Livewire::test('pages::client.devices')
        ->assertSee('This device')
        ->call('revoke', 'cred_laptop');

    Http::assertNotSent(fn (Request $request) => $request->method() === 'DELETE');
});

it('says so when the Director keeps device management to its own machine', function () {
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_paired', 'cred_laptop', 'laptop', 'inst_fixture');
    Http::fake([director('credentials') => Http::response(['error' => 'Forbidden', 'code' => 'owner_only', 'detail' => 'owner only'], 403)]);

    Livewire::test('pages::client.devices')->assertSee('does not let this credential manage devices');
});

it('shows an admin each other member\'s devices with their name and role, apart from its own', function () {
    meOnDirector(meAs('admin'));
    Http::fake([
        director('members') => Http::response(['members' => [['id' => 'mem_sam', 'display_name' => 'Sam', 'role' => 'viewer', 'status' => 'active']]]),
        director('credentials') => Http::response(['credentials' => [
            deviceCredential(['member_id' => 'mem_me', 'name' => 'my-mac']),
            deviceCredential(['id' => 'cred_sam', 'member_id' => 'mem_sam', 'name' => 'sams-ipad']),
        ]]),
    ]);

    Livewire::test('pages::client.devices')
        ->assertSeeHtml('data-test="devices-others"')
        ->assertSee('Your devices')
        ->assertSee('Sam · Viewer')
        ->assertSeeInOrder(['my-mac', 'sams-ipad']);
});

it('says in plain words that a device cannot revoke itself', function () {
    Http::fake([
        director('credentials/cred_ipad') => Http::response(['error' => 'Conflict', 'code' => 'self_revoke', 'detail' => 'self'], 409),
        director('credentials') => Http::response(['credentials' => [deviceCredential()]]),
    ]);

    Livewire::test('pages::client.devices')->call('revoke', 'cred_ipad')->assertSee('A device cannot revoke itself');
});

it('offers Revoke only for a credential whose actions.revoke is true, and sends nothing otherwise', function (array $over, bool $shown) {
    Http::fake([
        director('credentials/cred_ipad') => Http::response(['id' => 'cred_ipad', 'revoked' => true]),
        director('credentials') => Http::response(['credentials' => [deviceCredential($over)]]),
    ]);
    fakeDirectorBackground();

    $page = Livewire::test('pages::client.devices')->assertSee('ipad');
    $shown ? $page->assertSeeHtml('data-test="revoke"') : $page->assertDontSeeHtml('data-test="revoke"');
    $page->call('revoke', 'cred_ipad');

    $shown
        ? Http::assertSent(fn (Request $request) => $request->method() === 'DELETE' && $request->url() === director('credentials/cred_ipad'))
        : Http::assertNotSent(fn (Request $request) => $request->method() === 'DELETE');
})->with([
    'no actions' => [['actions' => null], false],
    'false' => [['actions' => ['revoke' => false]], false],
    'true, someone else\'s device' => [['member_id' => 'mem_sam', 'actions' => ['revoke' => true]], true],
]);

it('says a lost pairing code cannot be shown again', function () {
    connectClientWeb();
    Http::fake([director('pairings') => Http::response('Bad Gateway', 502), director('credentials') => Http::response(['credentials' => [], 'pairings' => []])]);
    fakeDirectorBackground();

    Livewire::test('pages::client.devices')->set('name', 'ipad')->call('pair')->assertSee('Asking again makes another one');
});
