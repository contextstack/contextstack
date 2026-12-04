<?php

use App\Client\Connection;
use App\Client\ConnectionStore;

/**
 * A settings file whose reads and writes can be steered: each read answers the next of $reads (the last one repeats),
 * and a write to a temporary file takes only $takes bytes.
 */
class SteeredFile
{
    /** @var list<string> */
    public static array $reads = [];

    public static ?int $takes = null;

    /** @var list<string> */
    public static array $renamed = [];

    /** @var list<string> */
    public static array $removed = [];

    /** @var resource|null */
    public $context;

    private string $content = '';

    private int $at = 0;

    public function stream_open(string $path, string $mode): bool
    {
        if ($mode[0] === 'r') {
            $this->content = count(self::$reads) > 1 ? array_shift(self::$reads) : self::$reads[0];
        }

        return true;
    }

    public function stream_read(int $count): string
    {
        $part = substr($this->content, $this->at, $count);
        $this->at += strlen($part);

        return $part;
    }

    public function stream_eof(): bool
    {
        return $this->at >= strlen($this->content);
    }

    public function stream_write(string $data): int
    {
        // Full after $takes bytes in all: PHP asks again for the rest of a short write.
        $taken = min(strlen($data), self::$takes ?? strlen($data));
        if (self::$takes !== null) {
            self::$takes -= $taken;
        }

        return $taken;
    }

    public function stream_lock(): bool
    {
        return true;
    }

    /** @return array<string, int> */
    public function stream_stat(): array
    {
        return ['mode' => 0100600];
    }

    /** @return array<string, int> */
    public function url_stat(string $path): array
    {
        return ['mode' => str_ends_with($path, '/dir') ? 0040700 : 0100600];
    }

    public function stream_metadata(): bool
    {
        return true;
    }

    public function rename(string $from, string $to): bool
    {
        self::$renamed[] = $to;

        return true;
    }

    public function unlink(string $path): bool
    {
        self::$removed[] = $path;

        return true;
    }
}

beforeEach(function () {
    stream_wrapper_register('steered', SteeredFile::class);
    SteeredFile::$reads = [];
    SteeredFile::$takes = null;
    SteeredFile::$renamed = [];
    SteeredFile::$removed = [];
});

afterEach(fn () => stream_wrapper_unregister('steered'));

function pairingOf(string $who): string
{
    return (string) json_encode(['mode' => Connection::Device, 'url' => "http://{$who}.test", 'token' => "csd_{$who}", 'credential_id' => "cred_{$who}",
        'name' => $who, 'installation' => "inst_{$who}"]);
}

it('takes a connection\'s token and installation from one reading of the settings', function () {
    // Another worker pairs anew right after the first reading.
    SteeredFile::$reads = [pairingOf('a'), pairingOf('b')];

    $connection = (new ConnectionStore('steered://settings/dir/connection.json', 'http://default.test', ''))->resolve();

    expect([$connection->url, $connection->token, $connection->credentialId, $connection->installation])
        ->toBe(['http://a.test', 'csd_a', 'cred_a', 'inst_a']);
});

it('never puts settings that were cut short over a good pairing', function (int $takes) {
    SteeredFile::$reads = [pairingOf('a')];
    SteeredFile::$takes = $takes;

    expect(fn () => (new ConnectionStore('steered://settings/dir/connection.json', 'http://default.test', ''))
        ->saveDevice('http://b.test', 'csd_b', 'cred_b', 'b', 'inst_b'))->toThrow(RuntimeException::class, 'could not be saved');
    expect(SteeredFile::$renamed)->toBe([])->and(SteeredFile::$removed)->toHaveCount(1);
})->with(['some bytes' => [20], 'none' => [0]]);

it('keeps the earlier pairing when the settings cannot be replaced', function (string $how) {
    $directory = connectClientWeb();
    $path = $directory.'/settings/connection.json';
    $store = new ConnectionStore($path, 'http://default.test', '');
    $store->saveDevice('http://a.test', 'csd_a', 'cred_a', 'a', 'inst_a');
    $before = file_get_contents($path);
    if ($how === 'the folder is read-only') {
        chmod(dirname($path), 0500);
    } else {
        rename($path, $path.'.kept');
        mkdir($path.'/full', 0700, true);
    }

    try {
        expect(fn () => $store->saveDevice('http://b.test', 'csd_b', 'cred_b', 'b', 'inst_b'))->toThrow(RuntimeException::class, 'could not be saved');
    } finally {
        chmod(dirname($path), 0700);
    }
    expect(file_get_contents($how === 'the folder is read-only' ? $path : $path.'.kept'))->toBe($before)
        ->and(glob($path.'.*.tmp'))->toBe([]);
})->with(['the folder is read-only', 'the rename fails']);
