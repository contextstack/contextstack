<?php

namespace App\Client\Exceptions;

use RuntimeException;

/**
 * Nothing was sent: the screen already holds as many requests whose answers were lost as it keeps keys for. Forgetting
 * one of them could run it twice, so a new request waits until one of them is answered (CLIENT-API.md §7.1).
 */
class TooManyUnanswered extends RuntimeException
{
    public function __construct(int $count)
    {
        parent::__construct('Nothing was sent. '.$count.' earlier requests here are still unanswered: they may or may not have arrived. Check them first (open their links, where there are any), or wait for the Director to answer and send one of them again: each one answered makes room. Sending one of them again is always safe.');
    }
}
