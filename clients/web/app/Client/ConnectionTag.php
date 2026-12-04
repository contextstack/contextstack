<?php

namespace App\Client;

use App\Client\Exceptions\NotConnected;

/**
 * Names the connection this device uses now without saying anything about its token, so a page left open can tell that
 * the device has been paired anew since: what was written as one credential is not sent as another unasked.
 */
final class ConnectionTag
{
    public static function now(): string
    {
        try {
            return self::of(app(ConnectionStore::class)->resolve());
        } catch (NotConnected) {
            return '';
        }
    }

    /**
     * The tag of a connection already in hand: a page checks and sends with the same one.
     */
    public static function of(Connection $connection): string
    {
        return hash_hmac('sha256', $connection->url."\0".$connection->token, (string) config('app.key'));
    }
}
