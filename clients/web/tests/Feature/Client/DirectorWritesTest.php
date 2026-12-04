<?php

use App\Client\Connection;
use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use Illuminate\Support\Facades\Http;

beforeEach(function () {
    connectClientWeb();
});

dataset('writes', [
    'POST' => [fn (DirectorClient $director) => $director->write('some/write', ['a' => 1], DirectorClient::newKey())],
    'PUT' => [fn (DirectorClient $director) => $director->put('some/write', ['a' => 1], DirectorClient::newKey())],
    'DELETE' => [fn (DirectorClient $director) => $director->remove('some/write', DirectorClient::newKey())],
]);

dataset('keyed writes', [
    'POST' => [fn (DirectorClient $director, string $key) => $director->write('some/write', ['a' => 1], $key)],
    'PUT' => [fn (DirectorClient $director, string $key) => $director->put('some/write', ['a' => 1], $key)],
    'DELETE' => [fn (DirectorClient $director, string $key) => $director->remove('some/write', $key)],
]);

it('takes a 5xx that may have followed the write for a lost answer', function (Closure $write, mixed $body, int $status) {
    Http::fake([director('').'some/write' => Http::response($body, $status)]);

    expect(fn () => $write(app(DirectorClient::class)))->toThrow(DirectorUnavailable::class, 'answer was lost');
})->with('writes')->with([
    'a proxy\'s 502' => ['<html>Bad Gateway</html>', 502],
    'a proxy\'s 504' => ['', 504],
    'the Director\'s own failure' => [['error' => 'x', 'code' => 'internal', 'detail' => 'x'], 500],
]);

it('keeps the Director\'s refusals as refusals', function (Closure $write, string $code, int $status) {
    Http::fake([director('').'some/write' => Http::response(['error' => 'x', 'code' => $code, 'detail' => 'x'], $status)]);

    expect(fn () => $write(app(DirectorClient::class)))->toThrow(DirectorRefused::class);
})->with('writes')->with([['gateway_unavailable', 502], ['gateway_refused', 502], ['gateway_owner_token', 502], ['idempotency_conflict', 409], ['conflict', 409], ['forbidden', 403], ['rate_limited', 429]]);

it('still says a read that failed was refused', function () {
    Http::fake([director('').'some/read' => Http::response('Bad Gateway', 502)]);

    expect(fn () => app(DirectorClient::class)->get('some/read'))->toThrow(DirectorRefused::class);
});

it('does not take a gateway failure for the answer to an earlier try that had none', function (Closure $write, string $how) {
    $answers = Http::sequence();
    $how === 'a 502' ? $answers->push('Bad Gateway', 502) : $answers->pushFailedConnection();
    Http::fake([director('').'some/write' => $answers->push(['error' => 'x', 'code' => 'gateway_unavailable', 'detail' => 'the gateway is down'], 502)]);
    $director = app(DirectorClient::class);

    // Keys are used once for all: these tests share theirs.
    $key = 'key-'.bin2hex(random_bytes(8));
    $send = fn () => $write($director, $key);
    expect($send)->toThrow(DirectorUnavailable::class);
    expect($send)->toThrow(DirectorUnavailable::class, 'answer was lost');
})->with('keyed writes')->with(['a 502', 'no answer']);

it('does not carry an unanswered try to another pairing', function () {
    Http::fake([director('').'some/write' => Http::sequence()->push('Bad Gateway', 502)->push(['error' => 'x', 'code' => 'gateway_unavailable', 'detail' => 'x'], 502)]);
    $key = DirectorClient::newKey();
    expect(fn () => app(DirectorClient::class)->write('some/write', [], $key))->toThrow(DirectorUnavailable::class);

    $other = new DirectorClient(new Connection(app(ConnectionStore::class)->resolve()->url, 'csd_other', Connection::Device));
    expect(fn () => $other->write('some/write', [], $key))->toThrow(DirectorRefused::class);
});

it('says a lost answer once, with the Director\'s own words only when it had some', function () {
    Http::fake([director('').'some/write' => Http::sequence()->push('Bad Gateway', 502)->push('<html>', 504)->push(['error' => 'x', 'code' => 'internal', 'detail' => 'the disk is full'], 500)]);
    $said = [];
    foreach ([1, 2, 3] as $try) {
        try {
            app(DirectorClient::class)->write('some/write', [], DirectorClient::newKey());
        } catch (DirectorUnavailable $lost) {
            $said[] = $lost->getMessage();
        }
    }

    expect($said[0])->toBe("The Director's answer was lost (502).")->and($said[1])->toBe("The Director's answer was lost (504).")
        ->and($said[2])->toStartWith("The Director's answer was lost (500). ")->toContain('disk is full');
});
