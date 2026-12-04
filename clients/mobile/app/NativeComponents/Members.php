<?php

namespace App\NativeComponents;

use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\IdentityStore;
use App\Client\Json;
use App\Native\DirectorScreen;
use App\Native\InviteQr;
use Illuminate\View\View;

/**
 * The Director's members (CLIENT-API.md §2, "Member management and enrollment"), as this credential may manage them:
 * owners see everyone, admins members and viewers. Change a role, disable or reactivate a member, invite someone new
 * or reissue a pending member's invite, revoke an unspent invite, list and revoke a member's devices, and issue a
 * recovery pairing for a member. Each change goes to the Director straight away: the app lock is the only device
 * unlock.
 *
 * Each member row's `actions` (`rename`, `set_role`, `reactivate`, `reissue`, `disable`, `recovery_codes`) and each
 * device row's `actions.revoke` alone decide which controls show, and the method behind each control sends nothing
 * when its action is not true.
 *
 * A new invite's or pairing's code, link and QR show once, in the answer that issued them, and are dropped when the
 * person taps Done or leaves the screen; nothing is written to the device.
 */
class Members extends DirectorScreen
{
    /** @var array<string, array<string, mixed>> member id => member */
    public array $members = [];

    /** @var list<array<string, mixed>> */
    public array $invites = [];

    /** @var list<array<string, mixed>> device credentials in the inventory this credential may see */
    public array $devices = [];

    public ?string $selected = null;

    public string $inviteName = '';

    public string $inviteRole = 'member';

    public string $recoveryName = '';

    /** The chosen member's display name as it is being edited. */
    public string $renameName = '';

    /**
     * A just-issued invite or recovery pairing, shown once.
     *
     * @var array{kind: string, name: string, code: string, link: string, expires_at: string}|array{}
     */
    public array $issued = [];

    public bool $loaded = false;

    /** This device's credential, labelled "This device" (the Director never offers to revoke it). */
    public string $thisDevice = '';

    public function mount(): void
    {
        $this->thisDevice = (string) app(ConnectionStore::class)->credentialId();
        $this->refresh();
    }

    public function refresh(): void
    {
        $this->attempt(function (DirectorClient $director): void {
            $this->members = [];
            foreach (Json::records($director->get('members')['members'] ?? null) as $member) {
                $id = Json::string($member['id'] ?? null);
                if ($id !== '') {
                    $this->members[$id] = $member;
                }
            }
            $this->invites = Json::records($director->get('invites')['invites'] ?? null);
            $this->devices = array_values(array_filter(Json::records($director->get('credentials')['credentials'] ?? null),
                fn (array $credential): bool => ($credential['kind'] ?? null) === 'device'));
            $this->loaded = true;
        });

        if ($this->selected !== null && ! isset($this->members[$this->selected])) {
            $this->selected = null;
        }
    }

    public function select(string $id): void
    {
        $this->selected = isset($this->members[$id]) ? $id : null;
        $this->recoveryName = '';
        $this->renameName = $this->selected !== null ? Json::string($this->members[$id]['display_name'] ?? null) : '';
        $this->problem = '';
    }

    public function closeDetail(): void
    {
        $this->selected = null;
    }

    /**
     * The roles this caller may give this member: the member row's own `assignable_roles` (the Director computes it with
     * the role route's rules), and none when the row does not say.
     *
     * @return list<string>
     */
    public function roleChoices(string $memberId): array
    {
        return Json::strings($this->members[$memberId]['assignable_roles'] ?? null);
    }

    /**
     * The roles an invite may carry: `me.invitable_roles`, and none when the Director does not say.
     *
     * @return list<string>
     */
    public function inviteRoleChoices(): array
    {
        return $this->identity()->invitableRoles ?? [];
    }

    /**
     * @param  array<string, mixed>  $member
     * @return list<array<string, mixed>>
     */
    public function devicesOf(array $member): array
    {
        return array_values(array_filter($this->devices, fn (array $device): bool => ($device['member_id'] ?? null) === ($member['id'] ?? false)));
    }

    public static function roleWords(string $role): string
    {
        return ucfirst($role);
    }

    /**
     * @param  array<string, mixed>  $member
     */
    public static function summary(array $member): string
    {
        $status = Json::string($member['status'] ?? null);

        return self::roleWords(Json::string($member['role'] ?? null)).($status !== '' && $status !== 'active' ? ' · '.$status : '');
    }

    /**
     * Whether the member's own `actions` offers this action to this credential.
     */
    public function memberAllows(string $memberId, string $action): bool
    {
        return isset($this->members[$memberId]) && self::action($this->members[$memberId], $action);
    }

    public function changeRole(string $memberId, string $role): void
    {
        if ($this->memberAllows($memberId, 'set_role') && in_array($role, $this->roleChoices($memberId), true) && ($this->members[$memberId]['role'] ?? null) !== $role) {
            $this->perform('member-role', $memberId, $role);
        }
    }

    public function disableMember(string $memberId): void
    {
        if ($this->memberAllows($memberId, 'disable')) {
            $this->perform('member-status', $memberId, 'disabled');
        }
    }

    public function reactivateMember(string $memberId): void
    {
        if ($this->memberAllows($memberId, 'reactivate')) {
            $this->perform('member-status', $memberId, 'active');
        }
    }

    /**
     * Rename the member (`PATCH members/{id}` with `display_name` alone). The member's `actions.rename` says whether it
     * is offered.
     */
    public function renameMember(string $memberId): void
    {
        if (! $this->memberAllows($memberId, 'rename')) {
            return;
        }
        $name = trim($this->renameName);
        $invalid = self::displayNameProblem($name);
        if ($invalid !== '') {
            $this->problem = $invalid;

            return;
        }
        if ($name === Json::string($this->members[$memberId]['display_name'] ?? null)) {
            return;
        }
        $this->perform('member-rename', $memberId, $name);
    }

    /**
     * Why a display name would be refused (trimmed, 1–100 UTF-8 bytes, no control characters), or '' when it is fine.
     */
    public static function displayNameProblem(string $name): string
    {
        if ($name === '' || strlen($name) > 100) {
            return 'Enter a name of up to 100 bytes (fewer characters for accented letters or emoji).';
        }
        if (preg_match('/\p{Cc}/u', $name) !== 0) {
            return 'A name cannot contain line breaks, tabs or other control characters.';
        }

        return '';
    }

    public function invite(): void
    {
        $name = trim($this->inviteName);
        if ($name === '' || ! in_array($this->inviteRole, $this->inviteRoleChoices(), true)) {
            $this->problem = 'Enter the person\'s name and choose a role.';

            return;
        }
        $this->perform('invite', '', $name);
    }

    public function reissue(string $memberId): void
    {
        if ($this->memberAllows($memberId, 'reissue')) {
            $this->perform('invite-reissue', $memberId, '');
        }
    }

    /**
     * Revoke an invite (`DELETE invites/{id}`) only when its row's `actions.revoke` is true.
     */
    public function revokeInvite(string $inviteId): void
    {
        foreach ($this->invites as $invite) {
            if (Json::string($invite['id'] ?? null) === $inviteId && self::action($invite, 'revoke')) {
                $this->perform('invite-revoke', $inviteId, '');

                return;
            }
        }
    }

    public function recoveryPairing(string $memberId): void
    {
        if (! $this->memberAllows($memberId, 'recovery_codes')) {
            return;
        }
        $name = trim($this->recoveryName);
        if (preg_match('/^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/', $name) !== 1) {
            $this->problem = 'Name the new device with letters, numbers, dots, dashes or underscores, starting with a letter or number (for example ipad).';

            return;
        }
        $this->perform('recovery-pair', $memberId, $name);
    }

    public function revokeDevice(string $credentialId): void
    {
        foreach ($this->devices as $device) {
            if (Json::string($device['id'] ?? null) === $credentialId && self::action($device, 'revoke')) {
                $this->perform('device-revoke', $credentialId, '');

                return;
            }
        }
    }

    public function done(): void
    {
        $this->issued = [];
        $this->refresh();
    }

    public function render(): View
    {
        $issuedQr = $this->issued !== [] && $this->issued['link'] !== '' ? InviteQr::dataUri($this->issued['link']) : '';

        return view('native.members', [
            'member' => $this->selected !== null ? ($this->members[$this->selected] ?? null) : null,
            'issuedQr' => $issuedQr,
        ]);
    }

    private function perform(string $action, string $target, string $value): void
    {
        $this->problem = '';
        $key = $action.':'.$target.':'.$value;

        try {
            match ($action) {
                'member-role' => $this->director()->put('members/'.rawurlencode($target), ['role' => $value], $this->keyFor($key), 'PATCH'),
                'member-status' => $this->director()->put('members/'.rawurlencode($target), ['status' => $value], $this->keyFor($key), 'PATCH'),
                'member-rename' => $this->director()->put('members/'.rawurlencode($target), ['display_name' => $value], $this->keyFor($key), 'PATCH'),
                'invite' => $this->show('invite', $value, $this->director()->write('invites', ['display_name' => $value, 'role' => $this->inviteRole], DirectorClient::newKey())->body),
                'invite-reissue' => $this->show('invite', Json::string($this->members[$target]['display_name'] ?? null), $this->director()->write('invites', ['member_id' => $target], DirectorClient::newKey())->body),
                'invite-revoke' => $this->director()->remove('invites/'.rawurlencode($target), $this->keyFor($key)),
                'recovery-pair' => $this->show('pairing', $value, $this->director()->write('pairings', ['name' => $value, 'member_id' => $target], $this->keyFor($key))->body),
                'device-revoke' => $this->director()->remove('credentials/'.rawurlencode($target), $this->keyFor($key)),
                default => null,
            };
        } catch (DirectorRefused $refused) {
            $this->answered($key);
            $words = $this->refused($refused);
            if ($refused->status !== 401) {
                $this->refresh();
                $this->problem = $refused->status === 409 ? 'The Director refused the change: '.$refused->detail : $words;
            }

            return;
        } catch (DirectorUnavailable $failure) {
            $fresh = in_array($action, ['member-role', 'member-status', 'member-rename'], true);
            if ($fresh) {
                $this->lost($key, $failure);
            }
            if (in_array($action, ['invite', 'invite-reissue'], true)) {
                // An invite has no replay: asking again would make a second pending member or a second code.
                $read = $this->reread(fn () => $this->refresh());
                if (! $this->signedOut) {
                    $this->problem = ($failure->status === null ? 'The Director could not be reached, so the invite' : $failure->getMessage().' The invite')
                        .' may have been created without reaching you. Check Invites below'.($read ? '' : ' once the Director answers').', and reissue it from there instead of inviting again.';
                }

                return;
            }
            if ($action === 'recovery-pair') {
                $this->answered($key);
                $this->problem = $this->pairingLost($failure);

                return;
            }
            $this->problem = $this->sayLost($failure, 'the change may not have arrived', 'Doing it again is safe.', fn () => $this->refresh(), $fresh);

            return;
        }

        $this->answered($key);
        if ($action === 'invite') {
            $this->inviteName = '';
        }
        if ($action === 'recovery-pair') {
            $this->recoveryName = '';
        }
        if ($action === 'member-rename' && $this->identity()?->isMe($target) === true) {
            // `me` carries this member's name: read it again.
            app(IdentityStore::class)->forget();
        }
        $this->problem = '';
        $this->refresh();
    }

    /**
     * Keep a new code for this screen only, to show once.
     *
     * @param  array<string, mixed>  $answer
     */
    private function show(string $kind, string $name, array $answer): null
    {
        $code = Json::string($answer['code'] ?? null);
        // The Director's own link names the address it advertises; a Director from before it sent one for pairings
        // gets the contextstack://pair link built from this device's address.
        $link = Json::string($answer['link'] ?? null);
        if ($link === '' && $kind === 'pairing') {
            $link = 'contextstack://pair?'.http_build_query(['url' => $this->director()->connection->url, 'code' => $code]);
        }
        $this->issued = [
            'kind' => $kind,
            'name' => Json::string($answer['name'] ?? null, $name),
            'code' => $code,
            'link' => $link,
            'expires_at' => Json::string($answer['expires_at'] ?? null),
        ];

        return null;
    }
}
