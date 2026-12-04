<?php

use App\Client\ConnectionStore;
use App\Native\AppLock;
use Illuminate\Support\Facades\Http;
use Native\Mobile\Facades\SecureStorage;
use Native\Mobile\Testing\Native;
use Tests\TestCase;

/*
|--------------------------------------------------------------------------
| Test Case
|--------------------------------------------------------------------------
|
| The closure you provide to your test functions is always bound to a specific PHPUnit test
| case class. By default, that class is "PHPUnit\Framework\TestCase". Of course, you may
| need to change it using the "pest()" function to bind a different classes or traits.
|
*/

pest()->extend(TestCase::class)
 // ->use(Illuminate\Foundation\Testing\RefreshDatabase::class)
    ->in('Feature');

/*
|--------------------------------------------------------------------------
| Expectations
|--------------------------------------------------------------------------
|
| When you're writing tests, you often need to check that values meet certain conditions. The
| "expect()" function gives you access to a set of "expectations" methods that you can use
| to assert different things. Of course, you may extend the Expectation API at any time.
|
*/

expect()->extend('toBeOne', function () {
    return $this->toBe(1);
});

/*
|--------------------------------------------------------------------------
| Functions
|--------------------------------------------------------------------------
|
| While Pest is very powerful out-of-the-box, you may have some testing code specific to your
| project that you don't want to repeat in every file. Here you can also expose helpers as
| global functions to help you to reduce the number of lines of code in your test files.
|
*/

const DirectorUrl = 'http://192.0.2.1:8780';

/** Every capability the Director advertises to an owner. */
const OwnerCapabilities = ['read_work', 'start_work', 'control_work', 'decide_run', 'approve_action', 'read_source_budgets', 'manage_source_budgets',
    'manage_director_budgets', 'manage_own_devices', 'manage_members', 'manage_member_devices', 'edit_projects', 'edit_backlog',
    'edit_decision_log', 'manage_schedules', 'manage_org_settings', 'sponsor_lead'];

/**
 * The owner's `GET me`: every capability, and the roles an owner may assign and invite.
 *
 * @return array<string, mixed>
 */
function ownerMe(): array
{
    return ['credential_id' => 'cred_ipad', 'owner' => true, 'member' => ['id' => 'mem_owner', 'display_name' => 'Owner'], 'role' => 'owner',
        'capabilities' => OwnerCapabilities, 'assignable_roles' => ['owner', 'admin', 'member', 'viewer'], 'invitable_roles' => ['admin', 'member', 'viewer']];
}

/**
 * A temporary connection file and lock file, no stray HTTP requests, and the fake bridge with secure storage.
 */
function isolateDevice(): void
{
    $directory = sys_get_temp_dir().'/cs-mobile-test-'.bin2hex(random_bytes(4));
    config(['client.settings_path' => $directory.'/connection.json', 'client.lock_path' => $directory.'/lock.json', 'client.director_url' => DirectorUrl]);
    Http::preventStrayRequests();
    Native::fakeBridge()->withSecureStorage();
}

/**
 * Pair this device. Register a screen's own fakes (and any `me`) before calling it: the first matching fake wins.
 */
function pairDevice(): void
{
    app(ConnectionStore::class)->saveDevice(DirectorUrl, 'csd_test_token', 'cred_ipad', 'iPad', 'inst_fixture');
    Http::fake([
        DirectorUrl.'/api/v1/client/projects' => Http::response(['projects' => []]),
        DirectorUrl.'/api/v1/client/me' => Http::response(ownerMe()),
        // An owner's Settings reads the advertised URL; none is set.
        DirectorUrl.'/api/v1/client/advertised-url' => Http::response(['url' => null]),
        // A Director without the member directory yet.
        DirectorUrl.'/api/v1/client/members/directory' => Http::response(['error' => 'Not found', 'code' => 'not_found'], 404),
    ]);
}

function lockApp(int $afterSeconds = 60): AppLock
{
    $lock = app(AppLock::class);
    $lock->setAfterSeconds($afterSeconds);
    $lock->enable();
    app()->forgetInstance(AppLock::class);

    return app(AppLock::class);
}

/**
 * The pairing this device keeps, as the Keychain holds it.
 *
 * @return array<string, mixed>
 */
function savedPairing(): array
{
    return (array) json_decode((string) SecureStorage::get(ConnectionStore::TokenKey), true);
}
