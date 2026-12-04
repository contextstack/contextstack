<?php

use App\Client\ConnectionStore;
use App\Client\DirectorMove;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use App\NativeComponents\Locked;
use App\NativeComponents\Settings;
use Illuminate\Support\Facades\Http;
use Native\Mobile\Events\App\AppBackgrounded;
use Native\Mobile\Events\App\AppForegrounded;
use Native\Mobile\Testing\Native;

const NewUrl = 'https://new.example.test:8443';

/**
 * A Keychain whose steps can fail: `fail` names the calls ('set', 'get', 'delete') that fail, by their order (from 1).
 */
class FaultyKeychain
{
    /** @var array<string, string> */
    public array $values = [];

    /** @var array<string, list<int>> */
    public array $fail = [];

    /** @var array<string, int> */
    public array $calls = [];

    public function fails(string $step): bool
    {
        $this->calls[$step] = ($this->calls[$step] ?? 0) + 1;

        return in_array($this->calls[$step], $this->fail[$step] ?? [], true);
    }
}

beforeEach(function () {
    isolateDevice();
    // Beside the settings, not among them: freezing those leaves the lock alone.
    config(['client.lock_path' => dirname(config('client.settings_path')).'-lock/lock.json']);
});

afterEach(function () {
    $directory = dirname(config('client.settings_path'));
    if (is_dir($directory)) {
        chmod($directory, 0700);
    }
});

function faultyKeychain(): FaultyKeychain
{
    $keychain = new FaultyKeychain;
    Native::fakeBridge()
        ->respondTo('SecureStorage.Set', function (array $params) use ($keychain): array {
            if ($keychain->fails('set')) {
                return ['success' => false];
            }
            $keychain->values[$params['key']] = (string) $params['value'];

            return ['success' => true];
        })
        ->respondTo('SecureStorage.Get', fn (array $params): array => $keychain->fails('get')
            ? ['status' => 'error', 'code' => 'x', 'message' => 'x']
            : ['value' => $keychain->values[$params['key']] ?? ''])
        ->respondTo('SecureStorage.Delete', function (array $params) use ($keychain): array {
            if ($keychain->fails('delete')) {
                return ['success' => false];
            }
            unset($keychain->values[$params['key']]);

            return ['success' => true];
        });

    return $keychain;
}

/**
 * Paired with the old Director, on a Keychain that has not failed yet.
 */
function pairedOnFaultyKeychain(): FaultyKeychain
{
    $keychain = faultyKeychain();
    pairDevice();
    $keychain->calls = [];

    return $keychain;
}

/** From here on nothing in the app's container can be made, replaced or removed. */
function freezeSettings(): void
{
    chmod(dirname(config('client.settings_path')), 0500);
}

/**
 * @return list<string> what the device would connect with now: "url token", or nothing
 */
function pairNow(): array
{
    try {
        $connection = app(ConnectionStore::class)->resolve();

        return [$connection->url.' '.$connection->token];
    } catch (NotConnected|TokenUnreadable) {
        return [];
    }
}

/**
 * Comes back to the app while it is locked, then says every "url token" the native stream was ever started with.
 *
 * @return list<string>
 */
function startedWith(): array
{
    lockApp();
    event(new AppBackgrounded);
    event(new AppForegrounded(secondsAway: 3600));

    return array_values(array_unique(array_map(
        fn (array $call): string => $call['params']['url'].' '.$call['params']['token'],
        Native::fakeBridge()->callsTo('DirectorEvents.Start'),
    )));
}

/**
 * An earlier build's pairing: its file, and what the Keychain held.
 *
 * @param  array<string, string>  $file
 */
function earlierBuild(FaultyKeychain $keychain, array $file, ?string $bare): void
{
    $path = config('client.settings_path');
    if (! is_dir(dirname($path))) {
        mkdir(dirname($path), 0700, true);
    }
    file_put_contents($path, json_encode($file));
    if ($bare !== null) {
        $keychain->values[ConnectionStore::TokenKey] = $bare;
    }
}

const OldPair = DirectorUrl.' csd_test_token';
const OldStream = DirectorUrl.'/api/v1/client/events csd_test_token';
const EarlierFile = ['url' => DirectorUrl, 'credential_id' => 'cred_ipad', 'name' => 'iPad', 'installation' => 'inst_fixture'];

it('keeps the whole earlier pairing when pairing again or moving cannot be saved', function (string $change, array $fail) {
    $keychain = pairedOnFaultyKeychain();
    $probed = app(ConnectionStore::class)->resolve();
    $before = $keychain->values;
    $keychain->calls = [];
    $keychain->fail = $fail;

    expect(fn () => $change === 'pair'
        ? app(ConnectionStore::class)->saveDevice(NewUrl, 'csd_new', 'cred_new', 'iPad', 'inst_new')
        : app(ConnectionStore::class)->moveTo(NewUrl, $probed))->toThrow(RuntimeException::class);

    $keychain->fail = [];
    expect($keychain->values)->toBe($before)->and(pairNow())->toBe([OldPair])->and(startedWith())->toBe([OldStream]);
})->with([
    'pairing, not written' => ['pair', ['set' => [1]]],
    'a move, not written' => ['move', ['set' => [1]]],
    'a move, not readable' => ['move', ['get' => [1]]],
]);

it('replaces a pairing in one Keychain write, whatever the container allows', function () {
    $keychain = pairedOnFaultyKeychain();
    $probed = app(ConnectionStore::class)->resolve();
    $keychain->calls = [];
    $lock = config('client.settings_path').'.lock';
    expect(is_file($lock))->toBeTrue();
    freezeSettings();

    app(ConnectionStore::class)->moveTo(NewUrl, $probed);
    expect(pairNow())->toBe([NewUrl.' csd_test_token'])->and($keychain->calls['set'])->toBe(1)->and($keychain->calls['delete'] ?? 0)->toBe(0);
});

it('pairs nothing when this install cannot be marked', function () {
    $keychain = faultyKeychain();
    mkdir(dirname(config('client.settings_path')), 0700, true);
    touch(config('client.settings_path').'.lock');
    freezeSettings();

    expect(fn () => app(ConnectionStore::class)->saveDevice(NewUrl, 'csd_new', 'cred_new', 'iPad', 'inst_new'))->toThrow(RuntimeException::class);
    expect($keychain->values)->toBe([])->and(pairNow())->toBe([]);
    Native::fakeBridge()->assertNotCalled('DirectorEvents.Start');
});

it('refuses a move checked with a connection this device no longer has', function (array $now) {
    $keychain = pairedOnFaultyKeychain();
    $probed = app(ConnectionStore::class)->resolve();
    app(ConnectionStore::class)->saveDevice(...[...['url' => DirectorUrl, 'token' => 'csd_test_token', 'credentialId' => 'cred_ipad', 'name' => 'iPad', 'installation' => 'inst_fixture'], ...$now]);
    $before = $keychain->values;

    expect(fn () => app(ConnectionStore::class)->moveTo(NewUrl, $probed))->toThrow(RuntimeException::class, 'paired again');
    expect($keychain->values)->toBe($before);
})->with([
    'another URL' => [['url' => 'https://other.example.test']],
    'another token' => [['token' => 'csd_other']],
    'another credential' => [['credentialId' => 'cred_other']],
    'another installation' => [['installation' => 'inst_other']],
]);

it('refuses a move after forgetting', function () {
    pairedOnFaultyKeychain();
    $probed = app(ConnectionStore::class)->resolve();
    app(ConnectionStore::class)->forget();

    expect(fn () => app(ConnectionStore::class)->moveTo(NewUrl, $probed))->toThrow(RuntimeException::class);
    expect(pairNow())->toBe([]);
});

it('says it forgot only once the Keychain record is gone, and can be asked again', function (array $fail) {
    $keychain = pairedOnFaultyKeychain();
    $keychain->calls = [];
    $keychain->fail = $fail;
    $starts = count(Native::fakeBridge()->callsTo('DirectorEvents.Start'));

    expect(fn () => app(ConnectionStore::class)->forget())->toThrow(RuntimeException::class);

    $keychain->fail = [];
    app(ConnectionStore::class)->forget();
    expect(pairNow())->toBe([])->and($keychain->values)->toBe([])->and(startedWith())->toBe([OldStream])
        ->and(count(Native::fakeBridge()->callsTo('DirectorEvents.Start')))->toBe($starts);
})->with(['not deleted' => [['delete' => [1]]], 'not known to be' => [['get' => [1]]]]);

it('does not take up a record from before the app was deleted and installed again', function () {
    $keychain = pairedOnFaultyKeychain();
    // iOS removes the container and keeps the Keychain.
    array_map(unlink(...), glob(config('client.settings_path').'*'));

    expect(pairNow())->toBe([])->and(app(ConnectionStore::class)->isConnected())->toBeFalse();
    $starts = count(Native::fakeBridge()->callsTo('DirectorEvents.Start'));
    startedWith();
    expect(count(Native::fakeBridge()->callsTo('DirectorEvents.Start')))->toBe($starts);

    app(ConnectionStore::class)->saveDevice(NewUrl, 'csd_new', 'cred_new', 'iPad', 'inst_new');
    expect(pairNow())->toBe([NewUrl.' csd_new']);
});

it('refuses a Keychain value that is not a whole record of this install', function (array $with, array $without) {
    $keychain = pairedOnFaultyKeychain();
    $record = [...savedPairing(), ...$with];
    foreach ($without as $key) {
        unset($record[$key]);
    }
    $keychain->values[ConnectionStore::TokenKey] = json_encode($record);

    expect(pairNow())->toBe([]);
})->with([
    'no token' => [[], ['token']], 'an empty token' => [['token' => ''], []], 'no URL' => [[], ['url']], 'no credential' => [[], ['credential_id']],
    'no install' => [[], ['install']], 'another install' => [['install' => str_repeat('a', 32)], []],
]);

it('refuses a Keychain value cut short', function () {
    $keychain = pairedOnFaultyKeychain();
    $keychain->values[ConnectionStore::TokenKey] = substr($keychain->values[ConnectionStore::TokenKey], 0, 40);

    expect(pairNow())->toBe([]);
});

it('takes over an earlier build\'s pairing without pairing again', function (array $file, ?string $bare) {
    $keychain = faultyKeychain();
    earlierBuild($keychain, $file, $bare);

    expect(pairNow())->toBe([OldPair])->and(pairNow())->toBe([OldPair])
        ->and(savedPairing())->toMatchArray(['url' => DirectorUrl, 'credential_id' => 'cred_ipad', 'token' => 'csd_test_token', 'name' => 'iPad', 'installation' => 'inst_fixture'])
        ->and(is_file(config('client.settings_path')))->toBeFalse()
        ->and(app(ConnectionStore::class)->installation())->toBe('inst_fixture')
        ->and($keychain->calls['set'])->toBe(1);

    app(ConnectionStore::class)->moveTo(NewUrl, app(ConnectionStore::class)->resolve());
    expect(pairNow())->toBe([NewUrl.' csd_test_token']);
})->with([
    'a bare token in the Keychain' => [EarlierFile, 'csd_test_token'],
    'a token in the file' => [[...EarlierFile, 'token' => 'csd_test_token'], null],
]);

it('keeps using an earlier build\'s pairing until it can be taken over', function (string $what) {
    $keychain = faultyKeychain();
    earlierBuild($keychain, EarlierFile, 'csd_test_token');
    if ($what === 'the Keychain') {
        $keychain->fail = ['set' => [1]];
    } else {
        freezeSettings();
    }

    expect(pairNow())->toBe([OldPair])->and($keychain->values[ConnectionStore::TokenKey])->toBe('csd_test_token');
    chmod(dirname(config('client.settings_path')), 0700);
    expect(pairNow())->toBe([OldPair])->and(savedPairing())->toMatchArray(['token' => 'csd_test_token']);
})->with(['the Keychain', 'the container']);

it('never goes back to an earlier build\'s file once there is a record', function () {
    $keychain = faultyKeychain();
    earlierBuild($keychain, EarlierFile, 'csd_test_token');
    pairNow();
    app(ConnectionStore::class)->saveDevice(NewUrl, 'csd_new', 'cred_new', 'iPad', 'inst_new');
    // The file could not go at the time, or came back with a backup.
    earlierBuild($keychain, [...EarlierFile, 'token' => 'csd_ancient'], null);

    expect(pairNow())->toBe([NewUrl.' csd_new'])->and(is_file(config('client.settings_path')))->toBeFalse();
});

it('does not write an earlier build\'s pairing over a newer one saved while it was being taken over', function () {
    $keychain = faultyKeychain();
    earlierBuild($keychain, EarlierFile, 'csd_test_token');
    $reads = 0;
    // Another runtime pairs anew between this one's read and its turn to write.
    $newer = json_encode([...EarlierFile, 'url' => NewUrl, 'token' => 'csd_newer', 'install' => str_repeat('b', 32)]);
    Native::fakeBridge()->respondTo('SecureStorage.Get', function (array $params) use ($keychain, &$reads, $newer): array {
        $value = $keychain->values[$params['key']] ?? '';
        if (++$reads === 1) {
            $keychain->values[$params['key']] = $newer;
            file_put_contents(config('client.settings_path').'.install', str_repeat('b', 32));
        }

        return ['value' => $value];
    });

    pairNow();
    expect($keychain->values[ConnectionStore::TokenKey])->toBe($newer)->and(pairNow())->toBe([NewUrl.' csd_newer']);
});

it('does not bring an earlier build\'s pairing back after it is forgotten', function (array $file, ?string $bare) {
    $keychain = faultyKeychain();
    earlierBuild($keychain, $file, $bare);

    app(ConnectionStore::class)->forget();
    expect(pairNow())->toBe([])->and($keychain->values)->toBe([])->and(is_file(config('client.settings_path')))->toBeFalse();
})->with([
    'a bare token in the Keychain' => [EarlierFile, 'csd_test_token'],
    'a token in the file' => [[...EarlierFile, 'token' => 'csd_test_token'], null],
]);

it('says on screen when a move or forgetting could not be saved', function () {
    Http::fake([NewUrl.'/api/v1/client/me' => Http::response(ownerMe(), 200, ['ContextStack-Installation' => 'inst_fixture'])]);
    $keychain = pairedOnFaultyKeychain();
    $keychain->fail = ['set' => [($keychain->calls['set'] ?? 0) + 1]];

    Native::test(Settings::class)->input('moveInput', NewUrl)->tap('Use new address')->assertSet('moveProblem', DirectorMove::NotSaved);
    expect(pairNow())->toBe([OldPair]);

    lockApp();
    $keychain->fail = ['delete' => [($keychain->calls['delete'] ?? 0) + 1]];
    Native::test(Locked::class)->call('forget')->assertNoNavigation()->assertSee('could be removed from this device');
});
