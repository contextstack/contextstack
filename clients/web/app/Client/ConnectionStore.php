<?php

namespace App\Client;

use App\Client\Exceptions\NotConnected;
use Closure;
use JsonException;
use RuntimeException;

/**
 * This device's connection to its Director, kept in one settings file (0600 in a 0700 directory), never in the
 * database. A paired device keeps its token there; a client on the Director's own machine keeps only the URL and
 * reads the local credential file at each request, so a rotated local credential is picked up at once.
 */
class ConnectionStore
{
    public function __construct(private readonly string $settingsPath, private readonly string $defaultUrl, private readonly string $localCredentialPath) {}

    public static function fromConfig(): self
    {
        return new self(
            (string) config('client.settings_path'),
            (string) config('client.director_url'),
            (string) config('client.local_credential'),
        );
    }

    /**
     * The connection to use: the saved device token, else the local credential.
     *
     * @throws NotConnected
     */
    public function resolve(): Connection
    {
        $saved = $this->saved();

        if (($saved['mode'] ?? null) === Connection::Device && is_string($saved['token'] ?? null) && $saved['token'] !== '') {
            return new Connection(
                url: $this->normaliseUrl((string) ($saved['url'] ?? $this->defaultUrl)),
                token: $saved['token'],
                mode: Connection::Device,
                credentialId: is_string($saved['credential_id'] ?? null) ? $saved['credential_id'] : null,
                name: is_string($saved['name'] ?? null) ? $saved['name'] : null,
                // From the same reading as the token: a second one could be another pairing's.
                installation: self::installationIn($saved),
            );
        }

        $token = $this->localToken();

        if ($token === null) {
            throw new NotConnected('This device is not paired, and the local credential file cannot be read.');
        }

        return new Connection($this->normaliseUrl((string) ($saved['url'] ?? $this->defaultUrl)), $token, Connection::Local);
    }

    public function isConnected(): bool
    {
        try {
            $this->resolve();

            return true;
        } catch (NotConnected) {
            return false;
        }
    }

    /**
     * The URL this device would use, connected or not.
     */
    public function url(): string
    {
        return $this->normaliseUrl((string) ($this->saved()['url'] ?? $this->defaultUrl));
    }

    public function localCredentialPath(): string
    {
        return $this->localCredentialPath;
    }

    public function saveDevice(string $url, string $token, string $credentialId, string $name, string $installation): void
    {
        $this->locked(fn () => $this->write(['mode' => Connection::Device, 'url' => $this->normaliseUrl($url), 'token' => $token,
            'credential_id' => $credentialId, 'name' => $name, 'installation' => $installation,
            'paired_at' => now()->utc()->format('Y-m-d\TH:i:s\Z')]));
    }

    /**
     * The Director installation this device paired with, or null when it paired before installations were kept (or
     * uses the local credential).
     */
    public function installation(): ?string
    {
        return self::installationIn($this->saved());
    }

    /**
     * @param  array<string, mixed>  $saved
     */
    private static function installationIn(array $saved): ?string
    {
        $installation = $saved['installation'] ?? null;

        return ($saved['mode'] ?? null) === Connection::Device && is_string($installation) && $installation !== '' ? $installation : null;
    }

    /**
     * Point this paired device at a new address for the same Director, keeping its token, credential, name and
     * installation. Only this device's settings change; the Director's advertised URL is the owner's setting.
     * Callers prove the new address is the same installation first (DirectorMove), and pass the connection they proved
     * it with: refused when this device has paired anew since, so a new credential never goes to an address checked for
     * another.
     *
     * @throws RuntimeException
     */
    public function moveDevice(string $url, Connection $probed): void
    {
        $this->locked(function () use ($url, $probed): void {
            $now = $this->resolve();
            if ($now->mode !== Connection::Device || $now->url !== $probed->url || $now->credentialId !== $probed->credentialId
                || ! hash_equals($now->token, $probed->token) || $now->installation !== $probed->installation) {
                throw new RuntimeException('This device was paired again in the meantime, so its address was not changed.');
            }

            $this->write([...array_filter($this->saved(), 'is_string'), 'url' => $this->normaliseUrl($url)]);
        });
    }

    public function saveLocal(string $url): void
    {
        $this->locked(fn () => $this->write(['mode' => Connection::Local, 'url' => $this->normaliseUrl($url)]));
    }

    public function forget(): void
    {
        $this->locked(function (): void {
            if (is_file($this->settingsPath)) {
                unlink($this->settingsPath);
            }
        });
    }

    public function normaliseUrl(string $url): string
    {
        return rtrim(trim($url), '/');
    }

    private function localToken(): ?string
    {
        if ($this->localCredentialPath === '' || ! is_file($this->localCredentialPath) || ! is_readable($this->localCredentialPath)) {
            return null;
        }

        $token = trim((string) file_get_contents($this->localCredentialPath));

        return $token === '' ? null : $token;
    }

    /**
     * @return array<string, mixed>
     */
    private function saved(): array
    {
        if (! is_file($this->settingsPath)) {
            return [];
        }

        try {
            $decoded = json_decode((string) file_get_contents($this->settingsPath), true, 8, JSON_THROW_ON_ERROR);
        } catch (JsonException) {
            return [];
        }

        return is_array($decoded) ? $decoded : [];
    }

    /**
     * Run one change at a time, across the app's PHP workers.
     *
     * @param  Closure(): void  $change
     */
    private function locked(Closure $change): void
    {
        $directory = dirname($this->settingsPath);
        if (! is_dir($directory) && ! mkdir($directory, 0700, true) && ! is_dir($directory)) {
            throw new RuntimeException("Cannot create {$directory}.");
        }
        $lock = @fopen($this->settingsPath.'.lock', 'c');
        if ($lock === false || ! flock($lock, LOCK_EX)) {
            throw new RuntimeException('The connection could not be changed just now.');
        }

        try {
            $change();
        } finally {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }

    /**
     * @param  array<string, string>  $settings
     */
    private function write(array $settings): void
    {
        $directory = dirname($this->settingsPath);

        if (! is_dir($directory) && ! mkdir($directory, 0700, true) && ! is_dir($directory)) {
            throw new RuntimeException("Cannot create {$directory}.");
        }

        $temporary = $this->settingsPath.'.'.bin2hex(random_bytes(4)).'.tmp';
        $json = json_encode($settings, JSON_PRETTY_PRINT | JSON_UNESCAPED_SLASHES | JSON_THROW_ON_ERROR)."\n";
        $previous = umask(0077);

        try {
            // A short write must never be renamed over a good pairing.
            if (@file_put_contents($temporary, $json) !== strlen($json) || ! @chmod($temporary, 0600) || ! @rename($temporary, $this->settingsPath)) {
                @unlink($temporary);

                throw new RuntimeException('The connection could not be saved on this device.');
            }
        } finally {
            umask($previous);
        }
    }
}
