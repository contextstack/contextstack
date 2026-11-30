@use('App\Native\LandRequests')
{{-- Where a job's land request is: its stage in words (and, waiting on the owner, why it did not approve itself); while landing, its steps and progress; then the landed sha,
     or why it went red (with the failing rules and the check's output tail) or was refused. --}}
@php($stage = LandRequests::stage($request))
<native:text ref="land-stage" class="text-base font-bold text-theme-on-surface">{{ LandRequests::words($request) }}</native:text>
@if ($stage === 'waiting_on_owner' && LandRequests::waitingWhy($request) !== '')
    <native:text ref="land-waiting-why" class="text-sm text-theme-on-surface-variant">{{ LandRequests::waitingWhy($request) }}</native:text>
@endif

@if ($stage === 'landing')
    <native:column ref="land-steps" class="w-full gap-1">
        @foreach (LandRequests::steps($request) as $step)
            <native:row native:key="land-step-{{ $loop->index }}" class="w-full gap-2 items-center">
                <native:icon name="{{ ['done' => 'checkmark.circle.fill', 'running' => 'arrow.triangle.2.circlepath', 'waiting' => 'circle'][$step['state']] }}"
                    a11y-label="{{ ucfirst($step['state']) }}"
                    class="{{ $step['state'] === 'waiting' ? 'text-theme-on-surface-variant' : 'text-theme-primary' }}" />
                <native:text class="{{ $step['state'] === 'running' ? 'text-sm font-bold text-theme-on-surface' : ($step['state'] === 'done' ? 'text-sm text-theme-on-surface' : 'text-sm text-theme-on-surface-variant') }}">{{ $step['label'] }}</native:text>
            </native:row>
        @endforeach
    </native:column>
    @php($progressLine = implode(' · ', array_filter([LandRequests::elapsed($request), LandRequests::rulesDone($request)])))
    @if ($progressLine !== '')
        <native:text ref="land-elapsed" class="text-sm text-theme-on-surface-variant">{{ $progressLine }}</native:text>
    @endif
    @if (LandRequests::rulesFailed($request) !== '')
        <native:text ref="land-rules-failed" class="text-sm text-theme-destructive">{{ LandRequests::rulesFailed($request) }}</native:text>
    @endif
@elseif ($stage === 'red')
    <native:column ref="land-red" class="w-full gap-2 p-3 rounded-lg border border-theme-destructive">
        @if (LandRequests::reason($request) !== '')
            <native:text ref="land-red-reason" class="text-sm text-theme-destructive">{{ LandRequests::reason($request) }}</native:text>
        @endif
        @php($failedRules = LandRequests::failedRules($request))
        @if ($failedRules !== [])
            <native:text class="text-sm font-bold text-theme-on-surface">Failing rules</native:text>
            @foreach ($failedRules as $rule)
                <native:text native:key="land-failed-{{ $loop->index }}" class="font-mono text-xs text-theme-on-surface">{{ $rule }}</native:text>
            @endforeach
        @endif
        @php($outputTail = LandRequests::outputTail($request))
        @if ($outputTail !== '')
            <native:text class="text-sm font-bold text-theme-on-surface">End of the check's output</native:text>
            <native:scroll-view ref="land-output-tail" class="w-full h-64 rounded-md bg-theme-surface-variant">
                <native:text class="font-mono text-xs whitespace-pre-wrap text-theme-on-surface p-2">{{ $outputTail }}</native:text>
            </native:scroll-view>
        @endif
    </native:column>
@elseif (LandRequests::detail($request) !== '')
    <native:text ref="land-stage-detail" class="{{ $stage === 'landed' ? 'font-mono text-sm text-theme-on-surface' : 'text-sm text-theme-destructive' }}">{{ LandRequests::detail($request) }}</native:text>
@endif
