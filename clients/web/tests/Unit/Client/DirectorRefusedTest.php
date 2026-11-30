<?php

use App\Client\Exceptions\DirectorRefused;

it('says the Director is too old for a route it does not have', function () {
    expect((new DirectorRefused(404, 'unknown_route', 'no such route'))->explain())
        ->toBe("This Director doesn't have this feature yet. Update it.");
});

it('keeps the Director\'s own words for a missing record', function () {
    expect((new DirectorRefused(404, 'not_found', 'no such action approval'))->explain())->toBe('no such action approval');
});
