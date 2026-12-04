<?php

namespace App\Native;

use App\Client\Connection;
use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\PairedAgain;
use App\Client\Exceptions\TokenUnreadable;
use App\Client\Exceptions\TooManyUnanswered;
use App\Client\WriteAnswer;
use Throwable;

/**
 * An Idempotency-Key names one request. It is worked out from the request itself (its path and body), a secret this
 * screen holds from mount, and how often this screen has seen that request answered. So the same request has the same key
 * until it is answered, however many answers or screens were left on the way, and no other request has
 * it; pressed again after its answer, it is another request under another key.
 *
 * Two requests with the same path and body can still be different requests (a start from one failed turn, and the
 * same start from another): the caller names what it is for in $for, which is part of the fingerprint.
 *
 * A request whose outcome is not known is kept, to count it: past MostUnanswered a new request is not sent
 * (TooManyUnanswered), and none is ever forgotten to make room: a deliberate trade of availability, so that nothing
 * runs twice. The count is best-effort: a write whose response never
 * came back, or that threw, may not be counted. Keys do not depend on it. It is let go only on an outcome: an answer, or a
 * refusal of this very write in the Director's own words. A lost answer, a 5xx, a 401, an idempotency_conflict, an
 * answer that is not one, or anything thrown says nothing of an earlier try.
 *
 * The keys belong to the pairing the screen was opened with; after a re-pair nothing is sent (PairedAgain).
 * (App\Livewire\KeepsKeys is the desktop's copy of the same rule.)
 */
trait KeepsKeys
{
    public const int MostUnanswered = 8;

    /**
     * Request fingerprint => its key, while its outcome is not known.
     *
     * @var array<string, string>
     */
    public array $keptKeys = [];

    /**
     * Request fingerprint => how many times this screen has seen it answered.
     *
     * @var array<string, int>
     */
    public array $keysAnswered = [];

    /** The secret each key is worked out with: in the snapshot before anything is sent. */
    public string $keySeed = '';

    /** The pairing this screen was opened with (pairing()). */
    public string $keysFor = '';

    /** Called from the screen's mount. */
    protected function mountKeepsKeys(): void
    {
        $this->keySeed = bin2hex(random_bytes(32));
        try {
            $connection = app(ConnectionStore::class)->resolve();
            $this->keysFor = self::pairing($connection);
        } catch (NotConnected|TokenUnreadable) {
            $this->keysFor = '';
        }
    }

    /**
     * Which pairing this is: the Director's installation and this device's credential. Not its address, which a
     * verified move changes while the pairing stays; but without an installation to prove it is the same Director, the
     * address is part of it.
     */
    private static function pairing(Connection $connection): string
    {
        $director = $connection->installation !== null && $connection->installation !== '' ? 'installation:'.$connection->installation : 'address:'.$connection->url;

        return hash('sha256', $director."\0".($connection->credentialId ?? 'token:'.hash('sha256', $connection->token)));
    }

    /** Whether $director sends as another pairing than the one this screen was opened with. */
    protected function pairedAgain(DirectorClient $director): bool
    {
        return self::pairing($director->connection) !== $this->keysFor;
    }

    /**
     * @param  array<string, mixed>  $body
     *
     * @throws PairedAgain|TooManyUnanswered|Throwable
     */
    protected function writeKept(DirectorClient $director, string $path, array $body, string $for = ''): WriteAnswer
    {
        if (self::pairing($director->connection) !== $this->keysFor) {
            throw new PairedAgain;
        }
        $request = self::fingerprint($path, $body, $for);
        if (! isset($this->keptKeys[$request]) && ! $this->hasRoom()) {
            throw new TooManyUnanswered(count($this->keptKeys));
        }
        $answered = $this->keysAnswered[$request] ?? 0;
        $key = hash_hmac('sha256', $request."\0".$answered, $this->keySeed);

        try {
            $answer = $director->write($path, $body, $key);
        } catch (DirectorRefused $refused) {
            if (self::settles($refused)) {
                unset($this->keptKeys[$request]);
            } else {
                $this->keptKeys[$request] = $key;
            }

            throw $refused;
        } catch (Throwable $unknown) {
            $this->keptKeys[$request] = $key;

            throw $unknown;
        }
        unset($this->keptKeys[$request]);
        $this->keysAnswered[$request] = $answered + 1;

        return $answer;
    }

    /**
     * Whether a request new to this screen may be sent now.
     */
    protected function hasRoom(): bool
    {
        return count($this->keptKeys) < self::MostUnanswered;
    }

    /**
     * Whether this request's outcome is not known.
     *
     * @param  array<string, mixed>  $body
     */
    protected function isUnanswered(string $path, array $body, string $for = ''): bool
    {
        return isset($this->keptKeys[self::fingerprint($path, $body, $for)]);
    }

    /**
     * Start over with the pairing in use now: what was kept was the earlier pairing's.
     */
    protected function keepKeysForNow(): void
    {
        $this->keptKeys = [];
        $this->keysAnswered = [];
        $this->mountKeepsKeys();
    }

    /**
     * A refusal of this very write, in the Director's own words: nothing was recorded under the key. A 401 comes
     * before the key is looked up, and an idempotency_conflict names something already recorded, so neither settles it.
     */
    private static function settles(DirectorRefused $refused): bool
    {
        return $refused->status !== 401 && ! in_array($refused->errorCode, ['idempotency_conflict', 'unexpected_answer', 'director_error'], true);
    }

    /**
     * @param  array<string, mixed>  $body
     */
    private static function fingerprint(string $path, array $body, string $for = ''): string
    {
        return hash('sha256', $for."\0".$path."\0".json_encode(self::canonical($body), JSON_THROW_ON_ERROR));
    }

    /**
     * The same content whatever order its fields came in; a list keeps its order, and a map stays a map.
     */
    private static function canonical(mixed $value): mixed
    {
        if (! is_array($value)) {
            return $value;
        }
        if (array_is_list($value)) {
            return array_map(self::canonical(...), $value);
        }
        ksort($value, SORT_STRING);

        return (object) array_map(self::canonical(...), $value);
    }
}
