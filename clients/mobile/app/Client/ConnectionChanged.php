<?php

namespace App\Client;

/**
 * This device's URL or credential is changing (ConnectionStore). First `settled: false`, before anything is written or
 * deleted: drop whatever uses the old ones. Then, after a pairing or a move only, `settled: true`: the new ones are saved.
 * Carries neither the URL nor the token.
 */
final readonly class ConnectionChanged
{
    public function __construct(public bool $settled) {}
}
