<?php

namespace App\Native;

use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use ContextStack\DirectorEvents\DirectorEvents;
use ContextStack\DirectorEvents\Events\StreamStatus;
use Illuminate\Support\Facades\Log;

/**
 * The Director's event stream for this launch (CLIENT-API.md §8), followed natively by the director-events plugin
 * while the app is in front. Screens hear its events with `#[On(StreamEvent::class)]` and refetch what changed; their
 * `#[Poll]` stays as the fallback, slowed while the stream is live.
 *
 * It follows the stream only when this device is paired, and only at the URL the device is paired with: the token
 * goes to that URL alone, in the `Authorization` header. A singleton for the launch, like the app lock.
 */
class LiveUpdates
{
    /** How often a screen still refetches while the stream is live, in seconds. */
    public const int LivePollSeconds = 60;

    private string $status = 'off';

    /** Whether a start has been asked for and not ended since. */
    private bool $following = false;

    /** The id of the current start, or '' when stopped or ended. What the native side says under another is dropped. */
    private string $stream = '';

    /**
     * What the native side heard while PHP was not listening (stopped, or between two starts) moved its cursor but
     * refreshed nothing, so the first hello of each start refetches, also when it replays.
     */
    private bool $firstHello = true;

    private bool $refetch = true;

    /** The credential the Director refused (401): not followed again until the device pairs anew. */
    private ?string $refusedCredential = null;

    public function __construct(private readonly DirectorEvents $events) {}

    /**
     * Follow the stream if this device is paired and it is not followed already.
     */
    public function follow(): void
    {
        if ($this->following || ! $this->connections()->isConnected()) {
            return;
        }

        try {
            $connection = $this->connections()->resolve();
        } catch (NotConnected|TokenUnreadable) {
            return;
        }

        if ($connection->credentialId !== null && $connection->credentialId === $this->refusedCredential) {
            return;
        }

        $this->stream = bin2hex(random_bytes(8));
        $this->firstHello = true;
        $this->following = $this->events->start($connection->url.DirectorClient::Prefix.'events', $connection->token, $this->stream);
        // Never the token: only the scheme and host, and whether the native side took the start.
        Log::info('Director event stream: '.($this->following ? 'start sent' : 'start not taken by the native side')
            .' ('.parse_url($connection->url, PHP_URL_SCHEME).'://'.parse_url($connection->url, PHP_URL_HOST).')');
    }

    /**
     * Stop following: the app went to the background, or this device forgot its Director. `$refused` when the
     * Director refused the credential (401), so the stream does not start again for it.
     */
    public function stop(bool $refused = false): void
    {
        if ($refused) {
            $this->refuseSavedCredential();
        }
        $this->following = false;
        $this->status = 'off';
        $this->stream = '';
        $this->events->stop();
    }

    /**
     * The native side says where the stream is. An end it chose itself (401, revoked, authorization changed) means a
     * new start is needed; after an authorization change the screens read `me` again, and the stream starts again
     * for the new role.
     */
    public function heard(StreamStatus $status): void
    {
        if (! $this->isCurrent($status->stream)) {
            return;
        }
        $this->status = $status->status;
        if ($status->status === StreamStatus::Live) {
            $this->refetch = $this->firstHello || $status->reason !== StreamStatus::Replay;
            $this->firstHello = false;
        }
        Log::info('Director event stream: '.$status->status.($status->reason !== '' ? ' ('.$status->reason.')' : ''));

        if ($status->status !== StreamStatus::Ended) {
            return;
        }
        $this->following = false;
        $this->stream = '';
        if ($status->reason === 'unauthorized') {
            $this->refuseSavedCredential();
        }
        if ($status->reason === 'authorization_changed') {
            $this->follow();
        }
    }

    /**
     * Read when needed: the store follows the configured paths, and this object lasts the launch.
     */
    private function connections(): ConnectionStore
    {
        return app(ConnectionStore::class);
    }

    private function refuseSavedCredential(): void
    {
        $this->refusedCredential = $this->connections()->credentialId();
    }

    /**
     * Whether something the native side sent belongs to the stream followed now. One still on its way when the device
     * paired again, moved or stopped does not: it says nothing about the new credential or address.
     */
    public function isCurrent(string $stream): bool
    {
        return $this->stream !== '' && $stream === $this->stream;
    }

    /**
     * Whether the hello just heard means the screens must refetch.
     */
    public function refetch(): bool
    {
        return $this->refetch;
    }

    /**
     * The id of the current start, or ''.
     */
    public function stream(): string
    {
        return $this->stream;
    }

    public function live(): bool
    {
        return $this->status === StreamStatus::Live;
    }

    public function status(): string
    {
        return $this->status;
    }
}
