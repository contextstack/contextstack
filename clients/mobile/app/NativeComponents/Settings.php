<?php

namespace App\NativeComponents;

use App\Client\ConnectionStore;
use App\Client\DirectorMove;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use App\Client\Identity;
use App\Client\IdentityStore;
use App\Client\Json;
use App\Native\AppLock;
use App\Native\DirectorScreen;
use App\NativeComponents\Members as MembersScreen;
use Illuminate\View\View;
use Native\Mobile\Attributes\On;
use Native\Mobile\Events\Biometric\Completed;
use Native\Mobile\Facades\Biometrics;

/**
 * This device's connection: which Director, under which paired credential. Forgetting it removes the token from the
 * phone; revoke the credential on the Director's machine as well if the phone is lost.
 *
 * The app lock is chosen here. Turning it on or off first asks for the device unlock, so the owner proves this device
 * can unlock before it can lock them out, and someone holding an unlocked app cannot quietly turn it off.
 *
 * A member renames themselves here (`PATCH members/{id}` with `display_name` alone). An owner
 * (`manage_org_settings`) also sets the Director's advertised URL, the origin its invite and pairing links name
 * (`GET`/`PUT advertised-url`). Both go to the Director straight away: past the app lock, actions need no unlock.
 *
 * When the Director moves, Director address points this device at its new address without pairing again, once the
 * new address answers with the stored installation (DirectorMove; this catches a wrong address, not an impostor, since the installation id is public). That changes only this device, not the advertised URL.
 */
class Settings extends DirectorScreen
{
    public string $url = '';

    public string $name = '';

    public string $credentialId = '';

    public bool $lockEnabled = false;

    /** Whether this device's own row in `GET members/directory` carries `actions.rename: true`. */
    public bool $renameAllowed = false;

    public int $lockAfter = AppLock::DefaultAfter;

    /** This member's display name as it is being edited. */
    public string $myName = '';

    public string $nameProblem = '';

    /** Whether the Director answered `GET advertised-url` for this credential: the setting shows only then. */
    public bool $advertisedLoaded = false;

    /** The advertised URL the Director has, or null when none is set. */
    public ?string $advertisedUrl = null;

    public string $advertisedInput = '';

    public string $advertisedProblem = '';

    /** The Director's new address as it is being typed. */
    public string $moveInput = '';

    public string $moveProblem = '';

    public function mount(): void
    {
        try {
            $connection = app(ConnectionStore::class)->resolve();
        } catch (NotConnected) {
            $this->replace('/connect');

            return;
        } catch (TokenUnreadable $unreadable) {
            $this->problem = $unreadable->getMessage();

            return;
        }

        $this->url = $connection->url;
        $this->name = (string) $connection->name;
        $this->credentialId = (string) $connection->credentialId;
        $this->readLock();
        $this->myName = (string) $this->identity()?->memberName;
        $this->renameAllowed = $this->ownRowAllowsRename();
        $this->readAdvertisedUrl();
    }

    /**
     * Read this device's own member row from `GET members/directory` (a bare list or `{members: [...]}`); renaming
     * yourself follows that row's `actions.rename`. A refused or unreachable directory offers no rename.
     */
    private function ownRowAllowsRename(): bool
    {
        $memberId = $this->identity()?->memberId;
        if ($memberId === null) {
            return false;
        }
        try {
            $answer = $this->director()->get('members/directory');
        } catch (DirectorRefused|DirectorUnavailable|NotConnected|TokenUnreadable) {
            return false;
        }
        foreach (Json::records(isset($answer['members']) ? $answer['members'] : array_values($answer)) as $member) {
            if (Json::string($member['id'] ?? null) === $memberId) {
                return self::action($member, 'rename');
            }
        }

        return false;
    }

    /**
     * Whether this credential renames itself here: its own member row's `actions.rename`, read on mount.
     */
    public function mayRenameSelf(): bool
    {
        return $this->renameAllowed && $this->identity()?->memberId !== null;
    }

    public function renameMe(): void
    {
        $memberId = $this->identity()?->memberId;
        if (! $this->mayRenameSelf() || $memberId === null) {
            return;
        }
        $name = trim($this->myName);
        $this->nameProblem = MembersScreen::displayNameProblem($name);
        if ($this->nameProblem !== '' || $name === $this->identity()?->memberName) {
            return;
        }

        $key = 'rename:'.$memberId.':'.$name;
        try {
            $this->director()->put('members/'.rawurlencode($memberId), ['display_name' => $name], $this->keyFor($key), 'PATCH');
        } catch (DirectorRefused $refused) {
            $this->answered($key);
            $this->nameProblem = $refused->status === 401 ? '' : $this->refused($refused);

            return;
        } catch (DirectorUnavailable $failure) {
            $this->lost($key, $failure);
            $now = null;
            if ($failure->status !== null) {
                // The one held stays until another is read: without one this card, and its warning, would not show.
                try {
                    $me = Identity::fromMe($this->director()->get('me'));
                    $now = $me->memberName;
                    app(IdentityStore::class)->hold($me);
                } catch (DirectorRefused $refused) {
                    if ($refused->status === 401) {
                        $this->refused($refused);

                        return;
                    }
                } catch (DirectorUnavailable) {
                }
            }
            $this->nameProblem = $this->sayLost($failure, 'the new name may not have arrived', match (true) {
                $failure->status === null => 'Renaming again is safe.',
                $now !== null => 'The Director has your name as '.$now.' now: check it before renaming again.',
                default => 'The name the Director has now could not be read: check it before renaming again.',
            });

            return;
        }

        $this->answered($key);
        app(IdentityStore::class)->forget();
        $this->myName = $name;
        $this->nameProblem = '';
    }

    /**
     * Read the advertised URL for an owner. Anyone else, and a Director that predates the setting, sees nothing.
     */
    private function readAdvertisedUrl(): void
    {
        $this->advertisedLoaded = false;
        $identity = $this->identity();
        if ($identity === null || ! $identity->can('manage_org_settings')) {
            return;
        }

        try {
            $this->advertisedUrl = Json::nullableString($this->director()->get('advertised-url')['url'] ?? null);
        } catch (DirectorRefused $refused) {
            if ($refused->status === 401) {
                $this->refused($refused);
            } elseif ($refused->status === 403) {
                app(IdentityStore::class)->forget();
            }

            return;
        } catch (DirectorUnavailable) {
            return;
        }

        $this->advertisedInput = (string) $this->advertisedUrl;
        $this->advertisedLoaded = true;
    }

    public function setAdvertisedUrl(): void
    {
        $url = trim($this->advertisedInput);
        if ($url === '') {
            $this->advertisedProblem = 'Enter the address other devices reach this Director at, such as https://director.example.ts.net, or clear it.';

            return;
        }
        $this->saveAdvertisedUrl($url);
    }

    public function clearAdvertisedUrl(): void
    {
        $this->saveAdvertisedUrl(null);
    }

    private function saveAdvertisedUrl(?string $url): void
    {
        if (! $this->advertisedLoaded) {
            return;
        }
        $this->advertisedProblem = '';
        $key = 'advertised-url:'.($url ?? '');
        try {
            $answer = $this->director()->put('advertised-url', ['url' => $url], $this->keyFor($key));
        } catch (DirectorRefused $refused) {
            $this->answered($key);
            $this->advertisedProblem = $refused->status === 401 ? '' : $this->refused($refused);
            if ($refused->status === 403) {
                $this->readAdvertisedUrl();
            }

            return;
        } catch (DirectorUnavailable $failure) {
            $this->lost($key, $failure);
            $this->advertisedProblem = $failure->status !== null ? $failure->getMessage()
                : 'The Director could not be reached, so the change may not have arrived. Saving again is safe.';

            return;
        }

        $this->answered($key);
        $this->advertisedUrl = Json::nullableString($answer['url'] ?? null);
        $this->advertisedInput = (string) $this->advertisedUrl;
        $this->advertisedProblem = '';
    }

    /**
     * Whether the address being typed would send this device's token over plain HTTP outside loopback and Tailscale.
     */
    public function plainHttpWarning(): bool
    {
        return DirectorMove::plainHttp($this->moveInput);
    }

    /**
     * Point this device at the Director's new address, once that address answers with the stored installation (a wrong-address check, not authentication).
     */
    public function moveDirector(): void
    {
        try {
            $this->moveProblem = (new DirectorMove(app(ConnectionStore::class), self::timeout()))->to($this->moveInput);
        } catch (NotConnected|TokenUnreadable $unusable) {
            $this->moveProblem = $unusable->getMessage();
        }
        if ($this->moveProblem !== '') {
            return;
        }

        $this->url = app(ConnectionStore::class)->url();
        $this->moveInput = '';
        app(IdentityStore::class)->forget();
        $this->readAdvertisedUrl();
    }

    private static function timeout(): int
    {
        $timeout = config('client.timeout');

        return is_int($timeout) ? $timeout : 15;
    }

    /**
     * Who this device acts for on the Director, from `GET me`: the member's name and role, or '' when it names no member.
     */
    public function memberLine(): string
    {
        $identity = $this->identity();
        if ($identity === null || $identity->memberId === null) {
            return '';
        }

        return trim(($identity->memberName !== '' ? $identity->memberName : $identity->memberId).' · '.$identity->roleWords(), ' ·');
    }

    public function turnOnLock(): void
    {
        $this->problem = '';
        Biometrics::prompt()->id('lock-on')->prompt();
    }

    public function turnOffLock(): void
    {
        $this->problem = '';
        Biometrics::prompt()->id('lock-off')->prompt();
    }

    public function lockAfterSeconds(int $seconds): void
    {
        app(AppLock::class)->setAfterSeconds($seconds);
        $this->readLock();
    }

    #[On(Completed::class)]
    public function unlocked(bool $success, ?string $id = null): void
    {
        if ($id !== 'lock-on' && $id !== 'lock-off') {
            return;
        }

        if (! $success) {
            $this->problem = 'Not unlocked, so the app lock did not change.';

            return;
        }

        $id === 'lock-on' ? app(AppLock::class)->enable() : app(AppLock::class)->disable();
        $this->problem = '';
        $this->readLock();
    }

    public function forget(): void
    {
        $this->forgetDirector();
    }

    public function render(): View
    {
        return view('native.settings', ['lockChoices' => AppLock::Choices]);
    }

    private function readLock(): void
    {
        $lock = app(AppLock::class);
        $this->lockEnabled = $lock->enabled();
        $this->lockAfter = $lock->afterSeconds();
    }
}
