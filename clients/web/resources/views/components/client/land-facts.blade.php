@props(['approval'])

{{--
    A hosted land approval's facts (CLIENT-API.md "Hosted land approvals", docs/design/hosted-land-client.md): the
    repository, the lane, the full pinned commit, the review reason, and both path flags said outright.
    A land requested from a job (App\Client\LandRequest) also shows its diff stat and, in host mode, where its check runs;
    its commit shows short, with the full object ID on hover and to copy.
--}}
@php
    $jobLand = \App\Client\LandRequest::is($approval);
    $commit = is_string($approval['commit'] ?? null) && $approval['commit'] !== '' ? $approval['commit'] : null;
    $flag = fn (mixed $value): string => match ($value) { true => __('yes'), false => __('no'), default => __('not inspected yet') };
@endphp
<dl class="grid gap-x-4 gap-y-2 text-sm sm:grid-cols-[10rem_minmax(0,1fr)]" data-test="land-facts">
    <dt class="text-zinc-500">{{ __('Repository') }}</dt>
    <dd class="font-mono text-xs" data-test="land-repo">{{ $approval['repo'] ?? '' }}</dd>
    <dt class="text-zinc-500">{{ __('Lane') }}</dt>
    <dd class="font-mono text-xs" data-test="land-lane">{{ $approval['lane'] ?? '' }}</dd>
    <dt class="text-zinc-500">{{ __('Commit') }}</dt>
    @if ($jobLand && $commit !== null)
        <dd class="flex flex-wrap items-center gap-2 font-mono text-xs" data-test="land-commit" data-commit="{{ $commit }}"
            x-data="{ copied: false, async copy() { if (await csCopy(@js($commit))) { this.copied = true; setTimeout(() => this.copied = false, 2000); } } }">
            <span title="{{ $commit }}">{{ substr($commit, 0, 12) }}</span>
            <flux:button size="xs" variant="ghost" icon="clipboard" type="button" x-on:click="copy()" :aria-label="__('Copy the full commit')">
                <span x-text="copied ? @js(__('Copied')) : @js(__('Full sha'))"></span>
            </flux:button>
        </dd>
    @else
        <dd class="break-all font-mono text-xs" data-test="land-commit">{{ $commit ?? __('not pinned yet') }}</dd>
    @endif
    @if (filled($approval['base'] ?? null))
        <dt class="text-zinc-500">{{ __('Onto') }}</dt>
        <dd class="break-all font-mono text-xs" data-test="land-base">{{ $approval['base'] }}</dd>
    @endif
    @if ($jobLand && filled($approval['diff_stat'] ?? null))
        <dt class="text-zinc-500">{{ __('Changes') }}</dt>
        <dd class="font-mono text-xs" data-test="land-diff-stat">{{ $approval['diff_stat'] }}</dd>
    @endif
    <dt class="text-zinc-500">{{ __('Protected paths changed') }}</dt>
    <dd data-test="land-protected">{{ $flag($approval['protected'] ?? null) }}</dd>
    <dt class="text-zinc-500">{{ __('Changes tracing/') }}</dt>
    <dd data-test="land-tracing">{{ $flag($approval['tracing'] ?? null) }}</dd>
    @if (filled($approval['review_reason'] ?? null))
        <dt class="text-zinc-500">{{ __('Review') }}</dt>
        <dd data-test="land-review">{{ $approval['review_reason'] }}</dd>
    @endif
</dl>
@if ($jobLand && ($approval['land_check'] ?? null) === 'host')
    <p class="text-sm text-amber-700 dark:text-amber-400" data-test="land-host-mode">{{ __('This check runs on your Mac with your full permissions (host mode).') }}</p>
@endif
