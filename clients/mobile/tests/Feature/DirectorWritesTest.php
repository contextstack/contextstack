<?php

use App\Client\ConnectionStore;
use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Exceptions\PairedAgain;
use App\Native\KeepsKeys;
use Illuminate\Http\Client\Request;
use Illuminate\Support\Facades\Http;

beforeEach(function () {
    isolateDevice();
    pairDevice();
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
    Http::fake([DirectorUrl.'/api/v1/client/'.'some/write' => Http::response($body, $status)]);

    expect(fn () => $write(app(DirectorClient::class)))->toThrow(DirectorUnavailable::class, 'answer was lost');
})->with('writes')->with([
    'a proxy\'s 502' => ['<html>Bad Gateway</html>', 502],
    'a proxy\'s 504' => ['', 504],
    'the Director\'s own failure' => [['error' => 'x', 'code' => 'internal', 'detail' => 'x'], 500],
]);

it('keeps the Director\'s refusals as refusals', function (Closure $write, string $code, int $status) {
    Http::fake([DirectorUrl.'/api/v1/client/'.'some/write' => Http::response(['error' => 'x', 'code' => $code, 'detail' => 'x'], $status)]);

    expect(fn () => $write(app(DirectorClient::class)))->toThrow(DirectorRefused::class);
})->with('writes')->with([['gateway_unavailable', 502], ['gateway_refused', 502], ['gateway_owner_token', 502], ['idempotency_conflict', 409], ['conflict', 409], ['forbidden', 403], ['rate_limited', 429]]);

it('still says a read that failed was refused', function () {
    Http::fake([DirectorUrl.'/api/v1/client/'.'some/read' => Http::response('Bad Gateway', 502)]);

    expect(fn () => app(DirectorClient::class)->get('some/read'))->toThrow(DirectorRefused::class);
});

it('does not take a gateway failure for the answer to an earlier try that had none', function (Closure $write, string $how) {
    $answers = Http::sequence();
    $how === 'a 502' ? $answers->push('Bad Gateway', 502) : $answers->pushFailedConnection();
    Http::fake([DirectorUrl.'/api/v1/client/'.'some/write' => $answers->push(['error' => 'x', 'code' => 'gateway_unavailable', 'detail' => 'the gateway is down'], 502)]);
    $director = app(DirectorClient::class);

    // Keys are used once for all: these tests share theirs.
    $key = 'key-'.bin2hex(random_bytes(8));
    $send = fn () => $write($director, $key);
    expect($send)->toThrow(DirectorUnavailable::class);
    expect($send)->toThrow(DirectorUnavailable::class, 'answer was lost');
})->with('keyed writes')->with(['a 502', 'no answer']);

it('says a lost answer once, with the Director\'s own words only when it had some', function () {
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => Http::sequence()->push('Bad Gateway', 502)->push('<html>', 504)->push(['error' => 'x', 'code' => 'internal', 'detail' => 'the disk is full'], 500)]);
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

/** A page that sends through KeepsKeys, to try what lets a key go. */
function keepingScreen(): object
{
    $page = new class
    {
        use KeepsKeys;

        /** @param  array<string, mixed>  $body */
        public function send(array $body, string $for = ''): void
        {
            $this->writeKept(app(DirectorClient::class), 'some/write', $body, $for);
        }

        public function seed(): void
        {
            $this->mountKeepsKeys();
        }

        /** @param  array<string, mixed>  $body */
        public static function of(array $body): string
        {
            return self::fingerprint('some/write', $body);
        }
    };
    $page->seed();

    return $page;
}

/** @return list<string> the key of each write sent */
function keysSent(): array
{
    return array_values(collect(Http::recorded(fn (Request $request) => str_ends_with($request->url(), '/some/write')))->map(fn (array $pair) => $pair[0]->header('Idempotency-Key')[0])->all());
}

it('keeps a lost request\'s key through answers that say nothing of the earlier try', function (Closure $answer) {
    $answers = Http::sequence()->push('Bad Gateway', 502);
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => $answer($answers)->push(['ok' => true], 201)]);
    $page = keepingScreen();
    foreach ([1, 2] as $try) {
        try {
            $page->send(['a' => 1]);
        } catch (Throwable) {
        }
    }
    // Still not known: it counts against the limit, and is still offered again.
    expect($page->keptKeys)->toHaveCount(1);
    $page->send(['a' => 1]);

    $keys = keysSent();
    expect($keys)->toHaveCount(3)->and(array_unique($keys))->toHaveCount(1)->and($page->keptKeys)->toBe([]);
})->with([
    'a 401' => [fn ($answers) => $answers->push(['error' => 'x', 'code' => 'unauthorized', 'detail' => 'x'], 401)],
    'an idempotency_conflict' => [fn ($answers) => $answers->push(['error' => 'x', 'code' => 'idempotency_conflict', 'detail' => 'x'], 409)],
    'an answer that is no answer' => [fn ($answers) => $answers->push('<html>Moved</html>', 302)],
    'another lost answer' => [fn ($answers) => $answers->push('', 504)],
]);

it('keeps the key when sending throws something it does not know', function () {
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => fn () => throw new RuntimeException('reading the answer failed')]);
    $page = keepingScreen();

    expect(fn () => $page->send(['a' => 1]))->toThrow(RuntimeException::class)->and($page->keptKeys)->toHaveCount(1);
});

it('lets a key go on a refusal of the write itself, and on an answer', function (array $answer) {
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => Http::sequence()->push('Bad Gateway', 502)->push(...$answer)]);
    $page = keepingScreen();
    foreach ([1, 2] as $try) {
        try {
            $page->send(['a' => 1]);
        } catch (Throwable) {
        }
    }

    expect($page->keptKeys)->toBe([]);
})->with([
    'answered' => [[['ok' => true], 201]],
    'replayed' => [[['ok' => true], 200]],
    'refused' => [[['error' => 'x', 'code' => 'forbidden', 'detail' => 'x'], 403]],
    'invalid' => [[['error' => 'x', 'code' => 'invalid_request', 'detail' => 'x'], 422]],
]);

it('gives a request the same key until it is answered, another request another, and the same one pressed after its answer a new one', function () {
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => Http::sequence()->push('Bad Gateway', 502)->push(['ok' => true], 201)->push(['ok' => true], 201)->push(['ok' => true], 201)]);
    $page = keepingScreen();
    foreach ([['a' => 1], ['a' => 1], ['b' => 1], ['a' => 1]] as $body) {
        try {
            $page->send($body);
        } catch (Throwable) {
        }
    }

    [$lost, $answered, $other, $again] = keysSent();
    expect($answered)->toBe($lost)->and($other)->not->toBe($lost)->and($again)->not->toBe($lost)->and($again)->not->toBe($other);
});

it('sends nothing kept for a screen opened under another pairing', function () {
    $page = keepingScreen();
    app(ConnectionStore::class)->saveDevice(DirectorUrl, 'csd_other', 'cred_other', 'iPad', 'inst_fixture');

    expect(fn () => $page->send(['a' => 1]))->toThrow(PairedAgain::class)->and(keysSent())->toBe([]);
});

it('takes a Director with no installation to prove it for another one at another address', function () {
    app(ConnectionStore::class)->saveDevice(DirectorUrl, 'csd_test_token', 'cred_ipad', 'iPad', '');
    $page = keepingScreen();
    app(ConnectionStore::class)->saveDevice('http://moved.example.ts.net', 'csd_test_token', 'cred_ipad', 'iPad', '');

    expect(fn () => $page->send(['a' => 1]))->toThrow(PairedAgain::class);
});

it('gives the same request made for two purposes two keys', function () {
    Http::fake([DirectorUrl.'/api/v1/client/some/write' => Http::response('Bad Gateway', 502)]);
    $page = keepingScreen();
    // Neither is answered, so only what each is for tells them apart.
    foreach (['for one', 'for another'] as $for) {
        try {
            $page->send(['a' => 1], $for);
        } catch (Throwable) {
        }
    }

    expect(array_unique(keysSent()))->toHaveCount(2);
});
