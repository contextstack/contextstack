<?php

namespace ContextStack\DirectorEvents\Events;

use Illuminate\Foundation\Events\Dispatchable;
use Native\Mobile\Events\Concerns\BroadcastsGlobally;

/**
 * Where the stream is: `connecting`; `live` (the Director said hello, so what a screen shows is refetched now);
 * `dropped` (it tries again after `retryMs`); or `ended`, with `reason` `stopped`, `background`, `unauthorized`,
 * `revoked` or `authorization_changed`. Heard by the live screen and by Laravel listeners alike.
 */
class StreamStatus implements BroadcastsGlobally
{
    use Dispatchable;

    public const string Connecting = 'connecting';

    public const string Live = 'live';

    public const string Dropped = 'dropped';

    public const string Ended = 'ended';

    /** A `live` status whose `hello` accepted the cursor: the Director replays what was missed, so no refetch. */
    public const string Replay = 'replay';

    public function __construct(
        public string $status,
        public string $reason = '',
        public int $retryMs = 0,
        /** The id PHP gave the start this came from; anything else is an earlier stream's. */
        public string $stream = '',
    ) {}
}
