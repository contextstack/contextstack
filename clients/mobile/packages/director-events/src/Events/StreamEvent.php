<?php

namespace ContextStack\DirectorEvents\Events;

use Illuminate\Foundation\Events\Dispatchable;
use Native\Mobile\Events\Contracts\DispatchableFromNative;

/**
 * One event from the Director's stream: `hello`, `change`, `run_event`, `run.land`, `land_request.updated` or a newer
 * one, with its `data:` decoded. A screen listens with `#[On(StreamEvent::class)]`.
 */
class StreamEvent implements DispatchableFromNative
{
    use Dispatchable;

    public function __construct(
        public string $name,
        public mixed $data = null,
        /** The id PHP gave the start this came from; anything else is an earlier stream's. */
        public string $stream = '',
    ) {}
}
