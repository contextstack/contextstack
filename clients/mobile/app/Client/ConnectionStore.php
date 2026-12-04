<?php

namespace App\Client;

use App\Client\Exceptions\NotConnected;
use App\Client\Exceptions\TokenUnreadable;
use Closure;
use Native\Mobile\Facades\SecureStorage;
use Native\Mobile\SecureStorageStatus;
use RuntimeException;

/**
 * This phone's connection to its Director, the only state the app keeps (the Director is the source of truth). All of
 * it is one value in the iOS Keychain (Android: EncryptedSharedPreferences) through the secure storage plugin: the URL,
 * credential id, token, name and installation. It is replaced in one write, so a token is never read with a URL it was
 * not saved with. A phone never runs a Director, so there is no local-credential mode here.
 *
 * iOS keeps Keychain items when an app is deleted. A random id in the app's container, made once before the first
 * pairing and never changed, is kept in the record too: a record from before a reinstall is not this install's.
 *
 * Earlier builds kept everything but the token in a file, with the token bare in the Keychain (or, earlier still, in the
 * file). That pairing becomes a record the first time it is read, only while nothing newer is there, and the file goes.
 *
 * Every change of the URL or credential (pairing, a move, forgetting) dispatches ConnectionChanged from here, so
 * nothing keeps using the old ones whichever screen made the change, also when the change fails.
 */
class ConnectionStore
{
    public const string TokenKey = 'contextstack.director_token';

    private const string Unreadable = 'This device\'s token could not be read from the Keychain just now. Try again in a moment; if it keeps happening, forget this Director in Settings and pair again.';

    public function __construct(private readonly string $settingsPath, private readonly string $defaultUrl) {}

    public static function fromConfig(): self
    {
        return new self(Json::string(config('client.settings_path')), Json::string(config('client.director_url')));
    }

    /**
     * @throws NotConnected
     * @throws TokenUnreadable
     */
    public function resolve(): Connection
    {
        $record = $this->record();

        if ($record === null) {
            throw new NotConnected('This device is not paired with a Director.');
        }

        return new Connection(
            url: $record['url'],
            token: $record['token'],
            mode: Connection::Device,
            credentialId: $record['credential_id'],
            name: $record['name'],
            installation: $record['installation'],
        );
    }

    /**
     * Whether this device is paired. A Keychain that cannot be read just now does not make it unpaired (TokenUnreadable).
     */
    public function isConnected(): bool
    {
        try {
            return $this->record() !== null;
        } catch (TokenUnreadable) {
            return true;
        }
    }

    /**
     * The URL this device would use, paired or not.
     */
    public function url(): string
    {
        return $this->recordOrNull()['url'] ?? $this->normaliseUrl($this->defaultUrl);
    }

    /**
     * The Director installation this device paired with, or null for a device paired before installations were kept.
     */
    public function installation(): ?string
    {
        return $this->recordOrNull()['installation'] ?? null;
    }

    /**
     * The paired credential's id, or null.
     */
    public function credentialId(): ?string
    {
        return $this->recordOrNull()['credential_id'] ?? null;
    }

    /**
     * Pair this device. When it fails the earlier pairing is as it was.
     *
     * @throws RuntimeException
     */
    public function saveDevice(string $url, string $token, string $credentialId, string $name, string $installation): void
    {
        event(new ConnectionChanged(settled: false));
        $this->locked(fn () => $this->put(['url' => $this->normaliseUrl($url), 'credential_id' => $credentialId, 'token' => $token,
            'name' => $name, 'installation' => $installation]));
        event(new ConnectionChanged(settled: true));
    }

    /**
     * Point this device at the same Director at a new address, as `$probed`: the connection whose token and installation
     * the new address was checked with. Refused when this device has paired anew since, so a new credential never goes
     * to an address checked for another. Nothing is sent to the Director's advertised URL.
     *
     * @throws RuntimeException
     */
    public function moveTo(string $url, Connection $probed): void
    {
        $this->locked(function () use ($url, $probed): void {
            $record = $this->record(migrate: false);
            if ($record === null || $record['url'] !== $probed->url || $record['credential_id'] !== $probed->credentialId
                || ! hash_equals($record['token'], $probed->token) || $record['installation'] !== $probed->installation) {
                throw new RuntimeException('This device was paired again in the meantime, so its address was not changed.');
            }
            event(new ConnectionChanged(settled: false));
            $this->put([...$record, 'url' => $this->normaliseUrl($url)]);
        });
        event(new ConnectionChanged(settled: true));
    }

    /**
     * Forget the Director.
     *
     * @throws RuntimeException when something of it is left; forgetting again tries again
     */
    public function forget(): void
    {
        event(new ConnectionChanged(settled: false));
        $this->locked(function (): void {
            // The earlier builds' file first: it may hold a token, and must not become a record once the Keychain is empty.
            $file = ! file_exists($this->settingsPath) || @unlink($this->settingsPath) || @file_put_contents($this->settingsPath, '{}') === 2;

            if (! SecureStorage::delete(self::TokenKey) || ! $file || SecureStorage::read(self::TokenKey)->status !== SecureStorageStatus::NotFound) {
                throw new RuntimeException('Not everything about this Director could be removed from this device. Try again; if it keeps happening, revoke this device on the Director.');
            }
        });
    }

    public function normaliseUrl(string $url): string
    {
        return rtrim(trim($url), '/');
    }

    /**
     * @return array{url: string, credential_id: string, token: string, name: string, installation: string|null}|null
     */
    private function recordOrNull(): ?array
    {
        try {
            return $this->record();
        } catch (TokenUnreadable) {
            return null;
        }
    }

    /**
     * This install's pairing, or null when there is none.
     *
     * @return array{url: string, credential_id: string, token: string, name: string, installation: string|null}|null
     *
     * @throws TokenUnreadable
     */
    private function record(bool $migrate = true): ?array
    {
        $install = $this->install();
        if ($install === null && ! is_file($this->settingsPath)) {
            return null;
        }

        $read = SecureStorage::read(self::TokenKey);
        if (! in_array($read->status, [SecureStorageStatus::Found, SecureStorageStatus::NotFound], true)) {
            throw new TokenUnreadable(self::Unreadable);
        }
        $stored = Json::string($read->value);

        if (str_starts_with($stored, '{')) {
            $record = Json::record(json_decode($stored, true, 4));
            if ($install === null || ($record['install'] ?? null) !== $install) {
                return null;
            }
            [$url, $credentialId, $token] = [Json::string($record['url'] ?? null), Json::string($record['credential_id'] ?? null), Json::string($record['token'] ?? null)];
            if ($url === '' || $credentialId === '' || $token === '') {
                throw new TokenUnreadable('This device\'s saved pairing is damaged, so nothing was sent. Forget this Director and pair again.');
            }
            if ($migrate) {
                $this->dropEarlierFile();
            }

            return ['url' => $url, 'credential_id' => $credentialId, 'token' => $token,
                'name' => Json::string($record['name'] ?? null), 'installation' => Json::nullableString($record['installation'] ?? null)];
        }

        $earlier = $this->earlier($stored);
        if ($earlier !== null && $migrate) {
            $this->migrate($earlier, $stored);
        }

        return $earlier;
    }

    /**
     * An earlier build's pairing: its file, with the token there or bare in the Keychain.
     *
     * @return array{url: string, credential_id: string, token: string, name: string, installation: string|null}|null
     */
    private function earlier(string $bare): ?array
    {
        $saved = is_file($this->settingsPath) ? Json::record(json_decode((string) @file_get_contents($this->settingsPath), true, 8)) : [];
        $credentialId = Json::string($saved['credential_id'] ?? null);
        // A token in the file is beside its own URL; one in the Keychain was saved with it.
        $token = Json::string($saved['token'] ?? null, $bare);
        if ($credentialId === '') {
            return null;
        }
        if ($token === '') {
            throw new TokenUnreadable(self::Unreadable);
        }

        return ['url' => $this->normaliseUrl(Json::string($saved['url'] ?? null, $this->defaultUrl)), 'credential_id' => $credentialId, 'token' => $token,
            'name' => Json::string($saved['name'] ?? null), 'installation' => Json::nullableString($saved['installation'] ?? null)];
    }

    /**
     * Make an earlier build's pairing a record, if the Keychain still holds what it was read with and the file still says
     * the same. Anything that fails leaves it as it was, for another time.
     *
     * @param  array{url: string, credential_id: string, token: string, name: string, installation: string|null}  $earlier
     */
    private function migrate(array $earlier, string $stored): void
    {
        try {
            $this->locked(function () use ($earlier, $stored): void {
                $now = SecureStorage::read(self::TokenKey);
                if (! in_array($now->status, [SecureStorageStatus::Found, SecureStorageStatus::NotFound], true)
                    || Json::string($now->value) !== $stored || $this->earlier($stored) !== $earlier) {
                    return;
                }
                $this->put($earlier);
            }, wait: false);
        } catch (RuntimeException) {
        }
    }

    /**
     * Replace the record, in one Keychain write, and drop an earlier build's file.
     *
     * @param  array{url: string, credential_id: string, token: string, name: string, installation: string|null}  $record
     */
    private function put(array $record): void
    {
        $install = $this->install() ?? $this->makeInstall();

        if (! SecureStorage::set(self::TokenKey, json_encode([...$record, 'install' => $install], JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR))) {
            throw new RuntimeException('The pairing could not be saved in the Keychain.');
        }
        $this->dropEarlierFile();
    }

    /**
     * Once there is a record, an earlier build's file is never read again; one that cannot go now goes another time.
     */
    private function dropEarlierFile(): void
    {
        if (is_file($this->settingsPath)) {
            @unlink($this->settingsPath);
        }
    }

    private function install(): ?string
    {
        $id = is_file($this->settingsPath.'.install') ? trim((string) @file_get_contents($this->settingsPath.'.install')) : '';

        return preg_match('/^[0-9a-f]{32}$/', $id) === 1 ? $id : null;
    }

    private function makeInstall(): string
    {
        $id = bin2hex(random_bytes(16));
        $temporary = $this->settingsPath.'.'.bin2hex(random_bytes(4)).'.tmp';
        if (@file_put_contents($temporary, $id) !== strlen($id) || ! @chmod($temporary, 0600) || ! @rename($temporary, $this->settingsPath.'.install')) {
            @unlink($temporary);

            throw new RuntimeException('The pairing could not be saved on this device.');
        }

        return $id;
    }

    /**
     * Run one change at a time, across every PHP runtime of this app.
     *
     * @param  Closure(): void  $change
     *
     * @throws RuntimeException when it cannot be held
     */
    private function locked(Closure $change, bool $wait = true): void
    {
        $directory = dirname($this->settingsPath);
        if (! is_dir($directory) && ! @mkdir($directory, 0700, true) && ! is_dir($directory)) {
            throw new RuntimeException('The pairing could not be saved on this device.');
        }
        $lock = @fopen($this->settingsPath.'.lock', 'c');
        if ($lock === false || ! flock($lock, $wait ? LOCK_EX : LOCK_EX | LOCK_NB)) {
            throw new RuntimeException('The pairing could not be changed on this device just now.');
        }

        try {
            $change();
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }
}
