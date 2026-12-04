<?php

namespace App\Client;

use Illuminate\Http\Client\ConnectionException;
use Illuminate\Http\Client\Response;
use Illuminate\Support\Facades\Http;
use RuntimeException;

/**
 * Follow a Director that moved to a new address without pairing again (CLIENT-API.md §2, ContextStack-Installation).
 * The new address must answer with the stored installation before this device's token goes there: first `GET me`
 * with no credential (a 401 that names the installation), and only on a match `GET me` with the device token, which
 * must answer 200 under the same installation. Then this device's settings take the new URL; nothing else changes.
 * The installation id is public (any 401 names it), so this catches a wrong address, not an impostor; the address
 * itself must be trusted (Tailscale or HTTPS).
 */
class DirectorMove
{
    public const string Header = 'ContextStack-Installation';

    public function __construct(private readonly ConnectionStore $connections, private readonly Identity $identity) {}

    /**
     * Move this device to $url. Returns '' when moved, or why nothing changed.
     */
    public function follow(string $url): string
    {
        $url = $this->connections->normaliseUrl($url);
        if ($this->connections->installation() === null) {
            return __('Pair again to move this device to the new address.');
        }

        // One reading: the token, and the installation the new address must answer as, belong together.
        $connection = $this->connections->resolve();
        $installation = $connection->installation;
        if ($installation === null) {
            return __('Pair again to move this device to the new address.');
        }

        // Without the token: an unknown host learns nothing it could use.
        $probe = $this->me($url, null);
        $answered = $probe?->header(self::Header) ?? '';
        if ($answered === '') {
            return __('No ContextStack Director answered at that address.');
        }
        if (! hash_equals($installation, $answered)) {
            return __('That\'s a different Director; pair again.');
        }

        $checked = $this->me($url, $connection->token);
        if ($checked === null) {
            return __('No ContextStack Director answered at that address.');
        }
        if (! hash_equals($installation, $checked->header(self::Header))) {
            return __('That\'s a different Director; pair again.');
        }
        if ($checked->status() === 401) {
            return __('The Director at that address did not accept this device. Nothing was changed.');
        }
        if ($checked->status() !== 200) {
            return __('The Director at that address answered :status. Nothing was changed.', ['status' => $checked->status()]);
        }

        $this->identity->forget();
        try {
            $this->connections->moveDevice($url, $connection);
        } catch (RuntimeException $failure) {
            return __('The new address was not saved: :why', ['why' => $failure->getMessage()]);
        }
        $this->identity->forget();

        return '';
    }

    /**
     * Whether $url sends credentials in the clear: plain HTTP to a host that is not loopback, not a Tailscale name
     * (*.ts.net) and not a Tailscale address (100.64.0.0/10). A warning only, as `cs pair` gives (cs_pair.py).
     */
    public static function plainHttp(string $url): bool
    {
        $parts = parse_url(trim($url));
        if (! is_array($parts) || strtolower($parts['scheme'] ?? '') !== 'http') {
            return false;
        }

        $host = strtolower(trim($parts['host'] ?? '', '[]'));
        if ($host === '' || $host === 'localhost' || str_ends_with(rtrim($host, '.'), '.ts.net')) {
            return false;
        }

        if (filter_var($host, FILTER_VALIDATE_IP, FILTER_FLAG_IPV4) !== false) {
            $address = (int) ip2long($host);

            return ($address >> 24) !== 127 && ($address >> 22) !== ((100 << 2) | (64 >> 6));
        }

        return $host !== '::1';
    }

    private function me(string $url, ?string $token): ?Response
    {
        $request = Http::acceptJson()->withoutRedirecting()->timeout((int) config('client.timeout', 15));
        if ($token !== null) {
            $request = $request->withToken($token);
        }

        try {
            return $request->get($url.DirectorClient::Prefix.'me');
        } catch (ConnectionException) {
            return null;
        }
    }
}
