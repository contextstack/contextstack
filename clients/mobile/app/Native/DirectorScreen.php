<?php

namespace App\Native;

use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use App\Client\Identity;
use App\Client\IdentityStore;
use App\Client\Json;
use Closure;
use ContextStack\DirectorEvents\Events\StreamEvent;
use ContextStack\DirectorEvents\Events\StreamStatus;
use Illuminate\Support\Facades\Log;
use Native\Mobile\Attributes\On;
use Native\Mobile\Edge\NativeComponent;
use Native\Mobile\Events\App\AppForegrounded;
use ReflectionClass;
use ReflectionProperty;
use RuntimeException;

/**
 * A screen that reads the Director. `attempt()` turns the Client API's failures into one line the screen can show,
 * so no screen renders a stack trace or a spinner that never ends. With the app lock on, a screen that is showing
 * when the app comes back after long enough away gives way to the locked screen.
 *
 * A control on a record is offered only when the record's `actions` says so (`action()`); a screen or section is
 * offered from the capabilities `GET me` advertises (`can()`), never from the role's name. A 401 clears
 * what the screen shows and offers to pair again or forget the Director; a 403 or 404 reads `me` again, since the
 * member's role or an assignment may have changed (docs/design/teams-step2.md, "Both clients").
 */
abstract class DirectorScreen extends NativeComponent
{
    public string $problem = '';

    /**
     * One Idempotency-Key per action until the Director has answered it: an answer lost on the way may still have
     * been recorded, so trying again must replay the same request, not make a second one (CLIENT-API.md §7.1).
     *
     * @var array<string, string> action => key
     */
    public array $actionKeys = [];

    /** The Director no longer accepts this device's credential (401): nothing from it is shown. */
    public bool $signedOut = false;

    /**
     * What a sign-out keeps: the route's record IDs and how the screen was opened, so its back button and a later
     * reconnect still work, and the owner's own Send back note. Everything else read from the Director goes back to its
     * default.
     */
    public const array KeptOnSignOut = ['conversationId', 'jobId', 'projectId', 'linked', 'thisDevice', 'sha',
        'sendBackNote', 'sendBackPending', 'sendBackPendingId', 'sendBackAs'];

    /**
     * The app's own listener has already decided whether this return locks it (Laravel's listeners run before the
     * live screen hears the event).
     */
    #[On(AppForegrounded::class)]
    public function returnedToApp(int $secondsAway = 0): void
    {
        if (app(AppLock::class)->locked()) {
            $this->replace('/locked');
        }
    }

    /** Live output arrives many times a second: a screen refetches for it at most this often. */
    public const int RunEventSeconds = 5;

    /** When this screen last refetched for the stream or its poll, in milliseconds (null: not yet). */
    protected ?float $streamRefreshedAt = null;

    /**
     * Whether this screen shows what a stream event changed (CLIENT-API.md §8): `change` (data {kind, id, revision,
     * record}), `run_event`, `run.land` or `land_request.updated`. None by default.
     *
     * @param  array<string, mixed>  $data
     */
    protected function followsStream(string $name, array $data): bool
    {
        return false;
    }

    /**
     * Refetch what this screen shows, after a stream event it follows or the stream's hello.
     */
    protected function refreshFromStream(): void
    {
        if (method_exists($this, 'refresh')) {
            $this->refresh();
        }
    }

    /**
     * An event from the Director's stream. A change of this member's authorization reads `me` again; an event this
     * screen follows refetches it (live output at most every RunEventSeconds).
     */
    #[On(StreamEvent::class)]
    public function streamEvent(string $name, mixed $data = null, string $stream = ''): void
    {
        if (! app(LiveUpdates::class)->isCurrent($stream) || $this->signedOut || ! is_array($data)) {
            return;
        }
        /** @var array<string, mixed> $data */
        if ($name === 'change' && ($data['kind'] ?? null) === 'authorization_changed') {
            app(IdentityStore::class)->forget();
        }
        if (! $this->followsStream($name, $data)) {
            return;
        }
        $now = (float) now()->getTimestampMs();
        if ($name === 'run_event' && $this->streamRefreshedAt !== null && $now - $this->streamRefreshedAt < self::RunEventSeconds * 1000) {
            return;
        }
        $this->streamRefreshedAt = $now;
        $this->refreshFromStream();
    }

    /**
     * The stream said hello (again). When one that stayed followed reconnects and the Director replays what was missed
     * (`reason` replay), those events arrive next and refresh the screen as they come. Otherwise what arrived while it
     * was away was missed, so the screen refetches (the reconnect order, CLIENT-API.md §8).
     */
    #[On(StreamStatus::class)]
    public function streamStatus(string $status, string $reason = '', int $retryMs = 0, string $stream = ''): void
    {
        if (app(LiveUpdates::class)->isCurrent($stream) && $status === StreamStatus::Live && app(LiveUpdates::class)->refetch() && ! $this->signedOut) {
            $this->streamRefreshedAt = (float) now()->getTimestampMs();
            $this->refreshFromStream();
        }
    }

    /**
     * For a screen's `#[Poll]`: whether to refetch on this turn. Always while the stream is not live; while it is,
     * only when the screen has not refetched for LiveUpdates::LivePollSeconds (the poll is the fallback).
     */
    protected function pollDue(): bool
    {
        $now = (float) now()->getTimestampMs();
        if (app(LiveUpdates::class)->live() && $this->streamRefreshedAt !== null
            && $now - $this->streamRefreshedAt < LiveUpdates::LivePollSeconds * 1000) {
            return false;
        }
        $this->streamRefreshedAt = $now;

        return true;
    }

    protected function keyFor(string $action): string
    {
        return $this->actionKeys[$action] ??= DirectorClient::newKey();
    }

    /**
     * The Director answered the action (recorded it or refused it), so a new attempt is a new request.
     */
    protected function answered(string $action): void
    {
        unset($this->actionKeys[$action]);
    }

    /**
     * A write whose answer was lost, where the action does not name one request: the same press can mean another one
     * later (archive, unarchive, archive), and a kept key would replay the first. So a 5xx does not keep it.
     */
    protected function lost(string $action, DirectorUnavailable $failure): void
    {
        if ($failure->status !== null) {
            $this->answered($action);
        }
    }

    /**
     * What to say of a write whose answer was lost. When nothing came back, the Director could not be reached. When a
     * 5xx did, its own words show, and what is on screen is read again ($reread): a later press that is another request
     * ($fresh) is only advised against what was really read.
     */
    protected function sayLost(DirectorUnavailable $failure, string $mayNot, string $again = '', ?Closure $reread = null, bool $fresh = false): string
    {
        if ($failure->status === null) {
            return trim('The Director could not be reached, so '.$mayNot.'. '.$again);
        }
        $read = $reread !== null && $this->reread($reread);
        if ($this->signedOut) {
            return $this->problem;
        }
        if ($fresh) {
            $again = $read
                ? 'This screen shows what the Director has now: check it before trying again, because someone may have changed it.'
                : 'What the Director has now could not be read: check it before trying again, because someone may have changed it.';
        }

        if ($reread !== null && ! $read && ! $fresh) {
            $again = trim($again.' This screen may be out of date: it could not be read again.');
        }

        return trim($failure->getMessage().' '.ucfirst(str_replace('may not have', 'may or may not have', $mayNot)).'. '.$again);
    }

    /** A pairing code whose answer was lost: asking again makes another one. */
    protected function pairingLost(DirectorUnavailable $failure): string
    {
        return ($failure->status === null ? '' : $failure->getMessage().' ').DirectorClient::PairingLost;
    }

    /** Reads that failed on this screen: each one counts, whatever a later read then makes of `problem`. */
    protected int $failedReads = 0;

    /**
     * Whether everything $read read came back.
     */
    protected function reread(Closure $read): bool
    {
        $before = $this->failedReads;
        $read();

        return $this->failedReads === $before;
    }

    protected function director(): DirectorClient
    {
        return app(DirectorClient::class);
    }

    /**
     * Who this credential acts for, or null when the Director could not say just now.
     */
    public function identity(): ?Identity
    {
        return app(IdentityStore::class)->current();
    }

    /**
     * Whether `me` was read but came without `capabilities`: the Director predates this app and nothing is offered,
     * so every screen says so (partials/signed-out) rather than showing an empty screen.
     */
    public function directorTooOld(): bool
    {
        return $this->identity()?->directorTooOld() === true;
    }

    /**
     * Whether to offer an action: the Director advertises the capability. Its refusals still win.
     */
    public function can(string $capability): bool
    {
        return app(IdentityStore::class)->can($capability);
    }

    /**
     * The words for a refusal, and what it means for the screen: a 401 signs the screen out; a 403 or 404 reads `me`
     * again before the screen refreshes.
     */
    protected function refused(DirectorRefused $refused): string
    {
        if ($refused->status === 401) {
            $this->signOut();

            return $this->problem;
        }
        if (in_array($refused->status, [403, 404], true)) {
            app(IdentityStore::class)->forget();
        }

        return $refused->explain();
    }

    /**
     * The Director refused this credential: clear everything this screen read from it (each property back to its
     * default) and offer to pair again or forget.
     */
    protected function signOut(): void
    {
        app(IdentityStore::class)->forget();
        app(LiveUpdates::class)->stop(refused: true);
        foreach ((new ReflectionClass($this))->getProperties(ReflectionProperty::IS_PUBLIC) as $property) {
            if ($property->getDeclaringClass()->getName() === static::class && ! $property->isStatic() && $property->hasDefaultValue()
                && ! in_array($property->getName(), self::KeptOnSignOut, true)) {
                $property->setValue($this, $property->getDefaultValue());
            }
        }
        $this->signedOut = true;
        $this->problem = 'The Director no longer accepts this device. It may have been revoked, or its member disabled. Pair again, or forget this Director.';
    }

    /**
     * A member's name: "you", their display name when this credential may list members, or their ID.
     */
    public function memberName(?string $memberId, ?string $displayName = null): string
    {
        if ($memberId === null || $memberId === '') {
            return $displayName ?? '';
        }
        if ($this->identity()?->isMe($memberId) === true) {
            return 'you';
        }

        return $displayName ?? app(IdentityStore::class)->memberNames()[$memberId] ?? $memberId;
    }

    /**
     * The name of a record's sponsor, responsible member or assignee: the `{role}_display_name` the Director sends
     * beside `{role}_member_id`, or the name looked up for the ID.
     *
     * @param  array<string, mixed>  $record
     */
    public function nameOn(array $record, string $role): string
    {
        return $this->memberName(Json::nullableString($record[$role.'_member_id'] ?? null), Json::nullableString($record[$role.'_display_name'] ?? null));
    }

    /**
     * Whether the record's own `actions` offers an action (`control`, `cancel`, `decide`, `answer`, `adopt`,
     * `archive`, `post`, `clear`, `land`, a backlog item's `start`, `done`, `reopen` and `drop`, a member's `rename`, `set_role`, `reactivate`, `reissue`, `disable` and
     * `recovery_codes`, a credential's `revoke`) to this caller. It alone decides whether the control shows: a record without
     * `actions`, or without that key, offers nothing.
     *
     * @param  array<string, mixed>  $record
     */
    public static function action(array $record, string $action): bool
    {
        $actions = $record['actions'] ?? null;

        return is_array($actions) && ($actions[$action] ?? false) === true;
    }

    /**
     * Who a needs-you item waits on, from its `assignee_member_id`: "Needs you" when it is this member's (or the
     * Director predates assignment), otherwise "Assigned to …".
     *
     * @param  array<string, mixed>  $item
     */
    public function assignment(array $item): string
    {
        $assignee = Json::nullableString($item['assignee_member_id'] ?? null);
        $identity = $this->identity();
        if ($assignee === null || $identity === null || $identity->memberId === null || $identity->isMe($assignee)) {
            return 'Needs you';
        }

        return 'Assigned to '.$this->nameOn($item, 'assignee');
    }

    /**
     * Whether to offer the decision on an action or land approval: the item's `actions.decide`.
     *
     * @param  array<string, mixed>  $item
     */
    public function mayDecideApproval(array $item): bool
    {
        return self::action($item, 'decide');
    }

    /**
     * Open a needs-you link in its screen here: an approval in Waiting, a job in its lane screen, a backlog item in
     * its project.
     */
    public function openLink(string $kind, string $id, string $projectId = ''): void
    {
        match ($kind) {
            'approval' => $this->navigate('/', ['approval' => $id]),
            'job' => $this->navigate('/lanes/'.rawurlencode($id)),
            'backlog' => $projectId !== '' ? $this->navigate('/projects/'.rawurlencode($projectId), ['item' => $id]) : null,
            default => null,
        };
    }

    public function reconnect(): void
    {
        $this->replace('/connect');
    }

    public function forgetDirector(): void
    {
        try {
            app(ConnectionStore::class)->forget();
        } catch (RuntimeException $failure) {
            $this->problem = $failure->getMessage();

            return;
        }
        app(AppLock::class)->disable();
        app(IdentityStore::class)->forget();
        $this->replace('/connect');
    }

    /**
     * @template T
     *
     * @param  Closure(DirectorClient): T  $call
     * @return T|null
     */
    protected function attempt(Closure $call): mixed
    {
        app(IdentityStore::class)->retry();

        try {
            $answer = $call($this->director());
            $this->problem = '';

            return $answer;
        } catch (NotConnected) {
            $this->replace('/connect');
        } catch (DirectorRefused $refused) {
            $this->problem = $this->refused($refused);
        } catch (TokenUnreadable $unreadable) {
            $this->problem = $unreadable->getMessage();
        } catch (DirectorUnavailable $unavailable) {
            Log::warning('The Director could not be reached.', ['error' => $unavailable->getMessage()]);
            $this->problem = 'The Director could not be reached. Check that Tailscale is on, then pull to refresh.';
        }

        $this->failedReads++;

        return null;
    }
}
