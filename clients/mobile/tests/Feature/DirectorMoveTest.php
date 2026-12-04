<?php

use App\Client\ConnectionStore;
use App\Client\DirectorMove;
use App\Native\LiveUpdates;
use App\NativeComponents\Settings;
use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Native\Mobile\Facades\SecureStorage;
use Native\Mobile\Testing\Native;

const MovedUrl = 'https://moved.example.test:8443';

beforeEach(function () {
    isolateDevice();
});

/**
 * Answer `GET me` at the new address: `$anonymous` without a token, `$signed` with one (status and installation
 * header, null for no header). Other hosts fall through to the fakes registered after it.
 *
 * @param  array{0: int, 1: string|null}  $anonymous
 * @param  array{0: int, 1: string|null}  $signed
 */
function fakeMovedDirector(array $anonymous, array $signed = [200, 'inst_fixture']): void
{
    Http::fake(function (Request $request) use ($anonymous, $signed) {
        if (! str_starts_with($request->url(), MovedUrl.'/')) {
            return null;
        }
        if ($request->url() === MovedUrl.'/api/v1/client/advertised-url') {
            // Settings reads it again once the device has moved.
            return Http::response(['url' => null], 200, ['ContextStack-Installation' => 'inst_fixture']);
        }
        expect($request->url())->toBe(MovedUrl.'/api/v1/client/me');
        [$status, $installation] = $request->hasHeader('Authorization') ? $signed : $anonymous;
        $body = $status === 200 ? ownerMe() : ['error' => 'Unauthorized', 'code' => 'unauthenticated', 'detail' => 'no credential'];

        return Http::response($body, $status, $installation === null ? [] : ['ContextStack-Installation' => $installation]);
    });
}

function tokenWentToMovedUrl(): bool
{
    return Http::recorded(fn (Request $request) => str_starts_with($request->url(), MovedUrl) && $request->hasHeader('Authorization'))->isNotEmpty();
}

it('moves to the same Director at a new address, keeping the token, credential, name and installation', function () {
    fakeMovedDirector([401, 'inst_fixture']);
    pairDevice();

    Native::test(Settings::class)
        ->input('moveInput', ' https://Moved.example.test:8443/some/path/ ')
        ->tap('Use new address')
        ->assertSet('moveProblem', '')
        ->assertSet('url', MovedUrl)
        ->assertSee(MovedUrl);

    expect(savedPairing())->toMatchArray(['url' => MovedUrl, 'credential_id' => 'cred_ipad', 'name' => 'iPad', 'installation' => 'inst_fixture'])
        ->and(app(ConnectionStore::class)->resolve()->token)->toBe('csd_test_token');
    // The first request to the new address carried no token; the second did, and then `me` was read afresh there.
    $moved = Http::recorded(fn (Request $request) => $request->url() === MovedUrl.'/api/v1/client/me')->map(fn (array $pair) => $pair[0]->hasHeader('Authorization'))->values()->all();
    expect($moved)->toBe([false, true, true]);
});

it('refuses a different Director and never sends it the token', function () {
    fakeMovedDirector([401, 'inst_other']);
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSet('moveProblem', DirectorMove::Different)->assertSet('url', DirectorUrl);

    expect(savedPairing()['url'])->toBe(DirectorUrl)->and(tokenWentToMovedUrl())->toBeFalse();
});

it('refuses an address that names no installation and never sends it the token', function () {
    fakeMovedDirector([401, null]);
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSet('moveProblem', DirectorMove::NoDirector);

    expect(savedPairing()['url'])->toBe(DirectorUrl)->and(tokenWentToMovedUrl())->toBeFalse();
});

it('changes nothing when the new address cannot be reached', function () {
    Http::fake(function (Request $request) {
        if (str_starts_with($request->url(), MovedUrl)) {
            throw new ConnectionException('timed out');
        }

        return null;
    });
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSet('moveProblem', DirectorMove::Unreachable);

    expect(savedPairing()['url'])->toBe(DirectorUrl)->and(tokenWentToMovedUrl())->toBeFalse();
});

it('asks a device paired before installations were kept to pair again, and calls nothing', function () {
    pairDevice();
    $saved = savedPairing();
    unset($saved['installation']);
    SecureStorage::set(ConnectionStore::TokenKey, json_encode($saved));

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSet('moveProblem', DirectorMove::PairAgain);

    expect(savedPairing()['url'])->toBe(DirectorUrl);
    Http::assertNotSent(fn (Request $request) => str_starts_with($request->url(), MovedUrl));
});

it('changes nothing when the same Director refuses this device\'s token', function () {
    fakeMovedDirector([401, 'inst_fixture'], [401, 'inst_fixture']);
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSee('did not accept this device')->assertSet('url', DirectorUrl);

    expect(savedPairing()['url'])->toBe(DirectorUrl)
        ->and(app(ConnectionStore::class)->isConnected())->toBeTrue();
});

it('changes nothing when the signed answer names another installation', function () {
    fakeMovedDirector([401, 'inst_fixture'], [200, 'inst_other']);
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')
        ->assertSet('moveProblem', DirectorMove::Different);

    expect(savedPairing()['url'])->toBe(DirectorUrl);
});

it('does not move a device that paired again while the new address was checked', function () {
    Http::fake(function (Request $request) {
        if ($request->url() !== MovedUrl.'/api/v1/client/me') {
            return null;
        }
        if ($request->hasHeader('Authorization')) {
            // Another screen pairs anew before this answer arrives.
            app(ConnectionStore::class)->saveDevice('https://other.example.test', 'csd_newer', 'cred_newer', 'iPad', 'inst_fixture');
        }

        return Http::response([], $request->hasHeader('Authorization') ? 200 : 401, ['ContextStack-Installation' => 'inst_fixture']);
    });
    pairDevice();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')->assertSet('moveProblem', DirectorMove::NotSaved);

    expect(savedPairing())->toMatchArray(['url' => 'https://other.example.test', 'token' => 'csd_newer', 'credential_id' => 'cred_newer']);
    foreach (Native::fakeBridge()->callsTo('DirectorEvents.Start') as $start) {
        expect($start['params']['url'])->not->toStartWith(MovedUrl);
    }
});

it('refuses an address without http or https', function () {
    pairDevice();

    Native::test(Settings::class)->input('moveInput', 'moved.example.test')->tap('Use new address')
        ->assertSee('including http or https');

    Http::assertNotSent(fn (Request $request) => ! str_starts_with($request->url(), DirectorUrl));
});

it('warns about plain HTTP on a LAN address only', function (string $address, bool $warns) {
    expect(DirectorMove::plainHttp($address))->toBe($warns);
})->with([
    'LAN http' => ['http://'.implode('.', [192, 168, 1, 20]).':8780', true],
    'LAN name' => ['http://director.lan:8780', true],
    'localhost' => ['http://localhost:8780', false],
    'loopback IP' => ['http://127.0.0.1:8780', false],
    'IPv6 loopback' => ['http://[::1]:8780', false],
    'ts.net' => ['http://director.example.ts.net:8780', false],
    'Tailscale 100.x' => ['http://'.implode('.', [100, 101, 102, 103]).':8780', false],
    'the range starts' => ['http://'.implode('.', [100, 64, 0, 0]).':8780', false],
    'just below it' => ['http://'.implode('.', [100, 63, 255, 255]).':8780', true],
    'the range ends' => ['http://'.implode('.', [100, 127, 255, 255]).':8780', false],
    'just above it' => ['http://'.implode('.', [100, 128, 0, 1]).':8780', true],
    'https' => ['https://'.implode('.', [192, 168, 1, 20]).':8780', false],
]);

it('shows the plain HTTP warning on Settings as the address is typed', function () {
    pairDevice();

    Native::test(Settings::class)
        ->assertDontSee(DirectorMove::PlainHttp)
        ->input('moveInput', 'http://'.implode('.', [192, 168, 1, 20]).':8780')->assertSee(DirectorMove::PlainHttp)
        ->input('moveInput', 'http://'.implode('.', [100, 101, 102, 103]).':8780')->assertDontSee(DirectorMove::PlainHttp);
});

it('follows the event stream at the new address after a move, and only there', function () {
    fakeMovedDirector([401, 'inst_fixture']);
    pairDevice();
    app(LiveUpdates::class)->follow();

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')->assertSet('moveProblem', '');

    $bridge = Native::fakeBridge();
    $starts = $bridge->callsTo('DirectorEvents.Start');
    // Stopped at the old address, then started at the new one with the same token.
    $bridge->assertCallOrder(['DirectorEvents.Start', 'DirectorEvents.Stop', 'DirectorEvents.Start']);
    expect($starts)->toHaveCount(2)
        ->and($starts[0]['params']['url'])->toBe(DirectorUrl.'/api/v1/client/events')
        ->and(end($starts)['params'])->toBe(['url' => MovedUrl.'/api/v1/client/events', 'token' => 'csd_test_token', 'stream' => app(LiveUpdates::class)->stream()]);
});

it('leaves the event stream alone when the move changes nothing', function () {
    fakeMovedDirector([401, 'inst_other']);
    pairDevice();
    app(LiveUpdates::class)->follow();
    $bridge = Native::fakeBridge();
    $before = [count($bridge->callsTo('DirectorEvents.Start')), count($bridge->callsTo('DirectorEvents.Stop'))];
    // Pairing stopped whatever there was and followed the paired address, once.
    expect($before)->toBe([1, 1])->and($bridge->callsTo('DirectorEvents.Start')[0]['params']['url'])->toBe(DirectorUrl.'/api/v1/client/events');

    Native::test(Settings::class)->input('moveInput', MovedUrl)->tap('Use new address')->assertSet('moveProblem', DirectorMove::Different);

    expect([count($bridge->callsTo('DirectorEvents.Start')), count($bridge->callsTo('DirectorEvents.Stop'))])->toBe([1, 1])
        ->and(app(LiveUpdates::class)->stream())->toBe($bridge->callsTo('DirectorEvents.Start')[0]['params']['stream']);
});
