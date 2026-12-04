<?php

use App\Client\ConnectionStore;
use App\Client\DirectorMove;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;
use Livewire\Livewire;

const MOVE_TO = 'https://moved.example.test';
const MOVE_ME = MOVE_TO.'/api/v1/client/me';

/**
 * A device paired with the fake Director (installation inst_fixture). Returns the settings file's path.
 */
function pairedForMove(): string
{
    $directory = connectClientWeb();
    unlink(config('client.local_credential'));
    app(ConnectionStore::class)->saveDevice('http://director.test', 'csd_device_secret', 'cred_phone', 'phone', 'inst_fixture');
    fakeDirectorBackground();

    return $directory.'/settings/connection.json';
}

/**
 * The new address answers `GET me`: without a token with $anonymous, with one with $authenticated.
 *
 * @param  Closure(): mixed  $anonymous
 * @param  Closure(): mixed  $authenticated
 */
function directorAtNewAddress(Closure $anonymous, Closure $authenticated): void
{
    meAt(MOVE_ME, fn (Request $request) => $request->hasHeader('Authorization') ? $authenticated() : $anonymous());
}

function unauthenticatedAs(?string $installation): mixed
{
    return Http::response(['error' => 'Unauthorized', 'code' => 'unauthenticated'], 401, $installation === null ? [] : [DirectorMove::Header => $installation]);
}

/**
 * @return array<string, mixed>
 */
function savedSettings(string $path): array
{
    return json_decode((string) file_get_contents($path), true);
}

function moveTokenNeverSent(): void
{
    Http::assertNotSent(fn (Request $request) => str_starts_with($request->url(), MOVE_TO) && $request->hasHeader('Authorization'));
}

it('moves a paired device to the same Director at a new address, keeping its pairing', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(
        fn () => unauthenticatedAs('inst_fixture'),
        fn () => Http::response([...meAs('owner'), 'credential_id' => 'cred_phone'], 200, [DirectorMove::Header => 'inst_fixture']),
    );

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO.'/')
        ->call('moveDirector')
        ->assertHasNoErrors()
        ->assertSet('moveProblem', '')
        ->assertSee(MOVE_TO);

    expect(savedSettings($settings))->toBe([...$before, 'url' => MOVE_TO])
        ->and(app(ConnectionStore::class)->resolve()->url)->toBe(MOVE_TO);

    // The token went to the new address only after the address named the same installation without it.
    $toNew = Http::recorded()->filter(fn (array $pair) => $pair[0]->url() === MOVE_ME)->map(fn (array $pair) => $pair[0]->header('Authorization'))->values()->all();
    expect($toNew[0])->toBe([])->and($toNew[1])->toBe(['Bearer csd_device_secret']);
});

it('refuses a different Director and never sends it the token', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(fn () => unauthenticatedAs('inst_other'), fn () => Http::response(meAs('owner'), 200, [DirectorMove::Header => 'inst_other']));

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'That\'s a different Director; pair again.');

    expect(savedSettings($settings))->toBe($before);
    moveTokenNeverSent();
});

it('refuses an address that does not name an installation and never sends it the token', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(fn () => unauthenticatedAs(null), fn () => Http::response(meAs('owner')));

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'No ContextStack Director answered at that address.');

    expect(savedSettings($settings))->toBe($before);
    moveTokenNeverSent();
});

it('changes nothing when the new address cannot be reached', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(fn () => Http::failedConnection(), fn () => Http::failedConnection());

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'No ContextStack Director answered at that address.');

    expect(savedSettings($settings))->toBe($before);
    moveTokenNeverSent();
});

it('asks a device paired before installations were kept to pair again', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    unset($before['installation']);
    file_put_contents($settings, json_encode($before));
    directorAtNewAddress(fn () => unauthenticatedAs('inst_fixture'), fn () => Http::response(meAs('owner'), 200, [DirectorMove::Header => 'inst_fixture']));

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'Pair again to move this device to the new address.');

    expect(savedSettings($settings))->toBe($before);
    Http::assertNotSent(fn (Request $request) => str_starts_with($request->url(), MOVE_TO));
});

it('changes nothing when the same Director refuses the device at the new address', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(fn () => unauthenticatedAs('inst_fixture'), fn () => unauthenticatedAs('inst_fixture'));

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'The Director at that address did not accept this device. Nothing was changed.');

    expect(savedSettings($settings))->toBe($before);
});

it('changes nothing when the authenticated answer names another installation', function () {
    $settings = pairedForMove();
    $before = savedSettings($settings);
    directorAtNewAddress(fn () => unauthenticatedAs('inst_fixture'), fn () => Http::response(meAs('owner'), 200, [DirectorMove::Header => 'inst_other']));

    Livewire::test('pages::client.connect')
        ->set('moveUrl', MOVE_TO)
        ->call('moveDirector')
        ->assertSet('moveProblem', 'That\'s a different Director; pair again.');

    expect(savedSettings($settings))->toBe($before);
});

it('refuses a move checked with a connection this device no longer has', function (array $now) {
    pairedForMove();
    $probed = app(ConnectionStore::class)->resolve();
    app(ConnectionStore::class)->saveDevice(...[...['url' => 'http://director.test', 'token' => 'csd_device_secret', 'credentialId' => 'cred_phone', 'name' => 'phone', 'installation' => 'inst_fixture'], ...$now]);
    $newer = app(ConnectionStore::class)->resolve();

    expect(fn () => app(ConnectionStore::class)->moveDevice(MOVE_TO, $probed))->toThrow(RuntimeException::class, 'paired again');
    expect(app(ConnectionStore::class)->resolve())->toEqual($newer);
})->with([
    'another URL' => [['url' => 'http://other.test']],
    'another token' => [['token' => 'csd_other']],
    'another credential' => [['credentialId' => 'cred_other']],
    'another installation' => [['installation' => 'inst_other']],
]);

it('says so on the page, and the newer pairing keeps its own address', function () {
    pairedForMove();
    directorAtNewAddress(fn () => unauthenticatedAs('inst_fixture'), function () {
        app(ConnectionStore::class)->saveDevice('http://other.test:8780', 'csd_newer', 'cred_newer', 'mac', 'inst_fixture');

        return Http::response([], 200, [DirectorMove::Header => 'inst_fixture']);
    });

    expect(app(DirectorMove::class)->follow('https://moved.example.test'))->toContain('was not saved');
    expect(app(ConnectionStore::class)->resolve()->url)->toBe('http://other.test:8780')
        ->and(app(ConnectionStore::class)->resolve()->token)->toBe('csd_newer');
});

it('warns about plain HTTP to a LAN address, but not to loopback, Tailscale or HTTPS', function (string $url, bool $warns) {
    expect(DirectorMove::plainHttp($url))->toBe($warns);
})->with([
    'LAN address' => ['http://'.implode('.', [192, 168, 1, 20]).':8780', true],
    'LAN name' => ['http://director.lan:8780', true],
    'localhost' => ['http://localhost:8780', false],
    'loopback IPv4' => ['http://127.0.0.1:8780', false],
    'loopback IPv6' => ['http://[::1]:8780', false],
    'ts.net' => ['http://director.example.ts.net:8780', false],
    'Tailscale 100.x' => ['http://'.implode('.', [100, 101, 102, 103]).':8780', false],
    'the range starts' => ['http://'.implode('.', [100, 64, 0, 0]).':8780', false],
    'just below it' => ['http://'.implode('.', [100, 63, 255, 255]).':8780', true],
    'the range ends' => ['http://'.implode('.', [100, 127, 255, 255]).':8780', false],
    'just above it' => ['http://'.implode('.', [100, 128, 0, 1]).':8780', true],
    'https' => ['https://'.implode('.', [192, 168, 1, 20]).':8780', false],
]);

it('shows the plain-HTTP warning on the page for a LAN address only', function () {
    pairedForMove();

    Livewire::test('pages::client.connect')
        ->assertSee('Director address')
        ->set('moveUrl', 'http://'.implode('.', [192, 168, 1, 20]).':8780')
        ->assertSee('This address uses plain HTTP. Use HTTPS to protect your credentials in transit.')
        ->set('moveUrl', 'http://'.implode('.', [100, 101, 102, 103]).':8780')
        ->assertDontSee('This address uses plain HTTP.');
});
