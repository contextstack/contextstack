<?php

namespace App\Client;

use App\Client\Exceptions\DirectorUnavailable;
use Illuminate\Support\Facades\Log;
use RuntimeException;

/**
 * Follow this device's Director to a new address without pairing again (CLIENT-API.md: `ContextStack-Installation`).
 * The new address must first answer `GET me` without a token with the installation this device paired with; only
 * then does the token go there, and only a 200 with the same installation moves the device. Anything else changes
 * nothing. Only this device's saved URL changes, never the Director's advertised URL.
 * The installation id is public (any 401 names it), so this catches a wrong address, not an impostor; the address
 * itself must be trusted (Tailscale or HTTPS).
 */
class DirectorMove
{
    public const string Unreachable = 'The Director could not be reached at that address. Check that Tailscale is on and the address is right.';

    public const string NoDirector = 'No ContextStack Director answered at that address.';

    public const string Different = 'That\'s a different Director; pair again.';

    public const string PairAgain = 'Pair again to move this device to the new address.';

    public const string NotSaved = 'The new address could not be saved on this device. Check that this device still connects; if not, pair again.';

    public const string PlainHttp = 'This address uses plain HTTP. Use HTTPS to protect your credentials in transit.';

    public function __construct(private readonly ConnectionStore $store, private readonly int $timeout = 15) {}

    /**
     * Move to the new address. Returns '' when the device now uses it, or why nothing changed.
     */
    public function to(string $address): string
    {
        $url = self::origin($address);
        if ($url === null) {
            return 'Enter the Director\'s full address, including http or https at the start.';
        }
        // One reading: the token, and the installation the new address must answer as, belong together.
        $connection = $this->store->resolve();
        $installation = $connection->installation;
        if ($installation === null) {
            return self::PairAgain;
        }

        try {
            $anonymous = DirectorClient::installationAt($url, null, $this->timeout);
            if ($anonymous['installation'] === '') {
                return self::NoDirector;
            }
            if (! hash_equals($installation, $anonymous['installation'])) {
                return self::Different;
            }

            $signed = DirectorClient::installationAt($url, $connection->token, $this->timeout);
        } catch (DirectorUnavailable $unavailable) {
            Log::warning('Moving the Director could not reach the new address.', ['error' => $unavailable->getMessage()]);

            return self::Unreachable;
        }

        if ($signed['status'] === 401) {
            return 'The Director at that address did not accept this device. Pair again to move it.';
        }
        if ($signed['status'] !== 200) {
            return 'The Director at that address answered '.$signed['status'].', so this device still uses the old address.';
        }
        if (! hash_equals($installation, $signed['installation'])) {
            return self::Different;
        }

        try {
            $this->store->moveTo($url, $connection);
        } catch (RuntimeException $failure) {
            Log::warning('The new Director address could not be saved.', ['error' => $failure->getMessage()]);

            return self::NotSaved;
        }

        return '';
    }

    /**
     * The origin (scheme://host[:port]) of an http or https address, or null when it is not one.
     */
    public static function origin(string $address): ?string
    {
        $address = trim($address);
        if (preg_match('#^https?://#i', $address) !== 1) {
            return null;
        }
        $parts = parse_url($address);
        $host = is_array($parts) ? ($parts['host'] ?? '') : '';
        if (! is_array($parts) || $host === '') {
            return null;
        }

        return strtolower($parts['scheme'] ?? 'http').'://'.strtolower($host).(isset($parts['port']) ? ':'.$parts['port'] : '');
    }

    /**
     * Whether to warn that an address sends the credentials in the clear, as `cs pair` does: plain http to anything
     * but this machine (localhost or a loopback IP), a `*.ts.net` name or a Tailscale address (100.64.0.0/10).
     */
    public static function plainHttp(string $address): bool
    {
        $url = self::origin($address);
        if ($url === null || ! str_starts_with($url, 'http://')) {
            return false;
        }
        $host = rtrim(trim((string) parse_url($url, PHP_URL_HOST), '[]'), '.');
        if ($host === 'localhost' || str_ends_with($host, '.ts.net')) {
            return false;
        }
        if (filter_var($host, FILTER_VALIDATE_IP, FILTER_FLAG_IPV6) !== false) {
            return inet_pton($host) !== inet_pton('::1');
        }
        $ip = filter_var($host, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false ? ip2long($host) : false;
        if ($ip === false) {
            return true;
        }

        return ($ip >> 24) !== 127 && ($ip >> 22) !== ((100 << 2) | (64 >> 6));
    }
}
