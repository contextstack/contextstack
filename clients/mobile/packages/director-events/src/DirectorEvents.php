<?php

namespace ContextStack\DirectorEvents;

/**
 * The native follower of the Director's event stream (`GET events`, CLIENT-API.md §8). While it runs, each event
 * arrives as {@see Events\StreamEvent} and its state as {@see Events\StreamStatus}. It stops on its own when the
 * Director answers 401, revokes the credential or changes this member's authorization, and while the app is in the
 * background (it opens again when the app comes back).
 *
 * The token is handed to the native side once, for the `Authorization: Bearer` header of that one URL. It never goes
 * in the URL, and the native side never logs it or sends it back.
 */
class DirectorEvents
{
    /**
     * Follow the stream at `$url` (the full events URL). Every event and status of this start carries `$stream`. False
     * when there is no native side or it refused.
     */
    public function start(string $url, string $token, string $stream): bool
    {
        return $this->call('DirectorEvents.Start', ['url' => $url, 'token' => $token, 'stream' => $stream]);
    }

    public function stop(): bool
    {
        return $this->call('DirectorEvents.Stop', []);
    }

    /**
     * @param  array<string, string>  $parameters
     */
    private function call(string $function, array $parameters): bool
    {
        if (! function_exists('nativephp_call')) {
            return false;
        }

        $answer = nativephp_call($function, (string) json_encode($parameters, JSON_UNESCAPED_SLASHES));
        $decoded = is_string($answer) ? json_decode($answer, true) : null;

        // The bridge answers the function's own data on success and adds a status only for an error.
        return ! (is_array($decoded) && ($decoded['status'] ?? null) === 'error');
    }
}
