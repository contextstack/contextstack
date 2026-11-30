{{-- A Director-level notice. A 401: the screen has cleared what it read from the Director; offer to pair again or
     forget it. A `me` without capabilities: the Director is too old for this app, and nothing is offered. --}}
@if ($signedOut)
    <native:row class="w-full gap-3">
        <native:button label="Pair again" variant="primary" class="flex-1" @tap="reconnect" />
        <native:button label="Forget this Director" variant="destructive" class="flex-1" @tap="forgetDirector" />
    </native:row>
@elseif ($screen->directorTooOld())
    <native:text ref="director-too-old" class="text-sm text-theme-destructive">This Director is too old for this app. Update it.</native:text>
@endif
