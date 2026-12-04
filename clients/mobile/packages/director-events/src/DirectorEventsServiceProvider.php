<?php

namespace ContextStack\DirectorEvents;

use Illuminate\Support\ServiceProvider;

class DirectorEventsServiceProvider extends ServiceProvider
{
    public function register(): void
    {
        $this->app->singleton(DirectorEvents::class);
    }
}
