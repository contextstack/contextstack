@props(['request'])

{{--
    Where a land requested from a job is (CLIENT-API.md "Request landing from a job"), read from its `stage` alone: an
    ordered list of stages (App\Client\LandRequest::steps), then the landed commit or the reason it ended red or
    refused. A stage this client does not know shows as its own word. While landing, the node's `progress` shows its
    step, elapsed time and failing rules so far; a red land shows its reason, failing rules and redacted output tail.
--}}
@php
    $stage = \App\Client\LandRequest::stage($request);
    $steps = \App\Client\LandRequest::steps($request);
    $commit = $stage === 'landed' ? \App\Client\LandRequest::landedCommit($request) : null;
    $reason = in_array($stage, ['refused', 'expired'], true) ? \App\Client\LandRequest::failureReason($request) : null;
    $progress = $stage === 'landing' ? \App\Client\LandRequest::progress($request) : null;
    $red = $stage === 'red' ? \App\Client\LandRequest::redDetail($request) : null;
@endphp
<div class="space-y-2" data-test="land-request-status" data-stage="{{ $stage }}">
    <ol class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
        @foreach ($steps as $step)
            <li class="flex items-center gap-1.5" data-test="land-step" data-step="{{ $step['stage'] }}" data-state="{{ $step['state'] }}" wire:key="land-step-{{ $step['stage'] }}">
                @if ($step['state'] === 'done')
                    <flux:icon.check-circle variant="micro" class="text-emerald-500" />
                @elseif ($step['state'] === 'current')
                    <flux:icon.arrow-right-circle variant="micro" @class([
                        'text-red-500' => in_array($step['stage'], ['red', 'refused', 'denied'], true),
                        'text-amber-500' => ! in_array($step['stage'], ['red', 'refused', 'denied'], true),
                    ]) />
                @else
                    <flux:icon.ellipsis-horizontal-circle variant="micro" class="text-zinc-400" />
                @endif
                <span @class([
                    'font-medium text-zinc-900 dark:text-zinc-100' => $step['state'] === 'current',
                    'text-zinc-600 dark:text-zinc-400' => $step['state'] === 'done',
                    'text-zinc-400 dark:text-zinc-500' => $step['state'] === 'ahead',
                ])>{{ $step['label'] }}</span>
            </li>
            @if (! $loop->last)
                <li aria-hidden="true" class="text-zinc-300 dark:text-zinc-600">›</li>
            @endif
        @endforeach
    </ol>

    @if ($progress !== null)
        <div class="space-y-1 rounded-lg bg-black/[.03] px-3 py-2 text-sm dark:bg-white/[.04]" data-test="land-progress" data-step="{{ $progress['step'] }}">
            <ol class="flex flex-wrap items-center gap-x-2 gap-y-1">
                @foreach (\App\Client\LandRequest::progressSteps($progress) as $step)
                    <li class="flex items-center gap-1.5" data-test="land-progress-step" data-step="{{ $step['step'] }}" data-state="{{ $step['state'] }}" wire:key="land-progress-{{ $step['step'] }}">
                        @if ($step['state'] === 'done')
                            <flux:icon.check-circle variant="micro" class="text-emerald-500" />
                        @elseif ($step['state'] === 'current')
                            <flux:icon.arrow-path variant="micro" class="animate-spin text-amber-500" />
                        @else
                            <flux:icon.ellipsis-horizontal-circle variant="micro" class="text-zinc-400" />
                        @endif
                        <span @class([
                            'font-medium text-zinc-900 dark:text-zinc-100' => $step['state'] === 'current',
                            'text-zinc-600 dark:text-zinc-400' => $step['state'] === 'done',
                            'text-zinc-400 dark:text-zinc-500' => $step['state'] === 'ahead',
                        ])>{{ $step['label'] }}</span>
                    </li>
                    @if (! $loop->last)
                        <li aria-hidden="true" class="text-zinc-300 dark:text-zinc-600">›</li>
                    @endif
                @endforeach
            </ol>
            <p class="text-xs text-zinc-500">
                @if ($progress['elapsed'] !== null)
                    <span data-test="land-progress-elapsed">{{ $progress['elapsed'] }}</span>
                @endif
                @if ($progress['rules_failed'] > 0)
                    · <span class="text-red-600 dark:text-red-400" data-test="land-progress-failing">{{ trans_choice(':count failing rule so far|:count failing rules so far', $progress['rules_failed']) }}</span>
                @endif
                @if ($progress['rules_done'] !== null)
                    · <span data-test="land-progress-done">{{ trans_choice(':count rule done|:count rules done', $progress['rules_done']) }}</span>
                @endif
            </p>
        </div>
    @endif

    @if ($red !== null)
        <div class="space-y-2 rounded-lg border border-red-500/30 bg-red-500/[.06] px-3 py-2" data-test="land-red">
            <p class="text-sm font-medium text-red-700 dark:text-red-400" data-test="land-request-reason">{{ $red['reason'] ?? __('No reason was recorded.') }}</p>
            @if ($red['failed'] !== [])
                <ul class="list-disc space-y-0.5 ps-5 text-sm text-zinc-800 dark:text-zinc-200" data-test="land-red-failed">
                    @foreach ($red['failed'] as $message)
                        <li class="break-words" wire:key="land-red-failed-{{ $loop->index }}">{{ $message }}</li>
                    @endforeach
                </ul>
            @endif
            @if ($red['output_tail'] !== null)
                <pre class="max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-md bg-black/5 px-3 py-2 font-mono text-xs dark:bg-white/[.07]" data-test="land-red-output">{{ $red['output_tail'] }}</pre>
            @endif
        </div>
    @endif

    @if ($stage === 'landed')
        <p class="text-sm text-zinc-600 dark:text-zinc-400" data-test="land-request-landed">
            {{ __('Landed as') }} <span class="break-all font-mono text-zinc-800 dark:text-zinc-200" data-test="land-request-commit">{{ $commit ?? '—' }}</span>
        </p>
    @elseif ($stage === 'refused')
        <p class="text-sm text-red-700 dark:text-red-400" data-test="land-request-reason">{{ $reason ?? __('No reason was recorded.') }}</p>
    @elseif ($stage === 'expired' && $reason !== null)
        <p class="text-sm text-red-700 dark:text-red-400" data-test="land-request-reason">{{ $reason }}</p>
    @endif
</div>
