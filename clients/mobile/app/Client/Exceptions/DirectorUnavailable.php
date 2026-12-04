<?php

namespace App\Client\Exceptions;

use RuntimeException;

/**
 * The Director could not be reached, or its answer was lost. A write that ends here may have been recorded, so the
 * page keeps its Idempotency-Key and a retry replays it (CLIENT-API.md §7.1).
 */
class DirectorUnavailable extends RuntimeException
{
    /** The 5xx that came instead of an answer; null when nothing came at all. */
    public ?int $status = null;

    public static function answeredWith(int $status, string $message): self
    {
        $lost = new self($message);
        $lost->status = $status;

        return $lost;
    }
}
