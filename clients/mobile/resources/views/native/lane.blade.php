<native:top-bar title="{{ $this->title() }}" subtitle="{{ (string) ($job['state'] ?? '') }}" back="true">
    <native:top-bar-action id="refresh" label="Refresh" icon="refresh" @tap="refresh" />
</native:top-bar>

<native:scroll-view class="w-full h-full bg-theme-background">
    <native:column class="w-full px-4 md:px-24 lg:px-48 py-6">
        <native:column class="w-full gap-4">
            @if ($problem !== '')
                <native:text ref="problem" class="text-sm text-theme-destructive">{{ $problem }}</native:text>
            @endif
            @include('native.partials.signed-out', ['screen' => $this])
            @if ($signedOut && ($sendBackPending !== null || trim($sendBackNote) !== ''))
                @if ($sendBackPending !== null)
                    <native:text ref="send-back-signed-out" class="text-base text-theme-on-surface">{{ \App\NativeComponents\Lane::SendBackSignedOut }}</native:text>
                @endif
                @if (trim($sendBackNote) !== '')
                    <native:text class="text-sm text-theme-on-surface-variant">Your Send back note, kept until you leave this screen:</native:text>
                    <native:text ref="send-back-kept-note" class="font-mono text-sm text-theme-on-surface">{{ $sendBackNote }}</native:text>
                @endif
            @endif
            @if ($this->sendBackUnknown())
                <native:text ref="send-back-unknown" class="text-base text-theme-on-surface">{{ \App\NativeComponents\Lane::SendBackUnknown }}</native:text>
                @if (trim((string) $sendBackPending) !== '')
                    <native:text class="text-sm text-theme-on-surface-variant">Your note, kept here:</native:text>
                    <native:text ref="send-back-kept-note" class="font-mono text-sm text-theme-on-surface">{{ $sendBackPending }}</native:text>
                @endif
                <native:button label="Check whether it arrived" variant="secondary" class="w-full" @tap="sendBackLand" />
            @endif

            @if ($loaded && $job !== [])
                @php($route = $this->modelRoute())
                @if ($this->planning())
                    <native:text class="text-sm text-theme-on-surface-variant">This is the lane's planning job: it writes the plan the coding job follows, and is never landed itself.</native:text>
                @elseif ($this->canDecide())
                    <native:text class="text-base font-bold text-theme-on-surface">The run is reported. Approve or reject its result.</native:text>
                    <native:row class="w-full gap-3">
                        <native:button label="Approve" variant="success" @tap="approveRun" />
                        <native:button label="Reject" variant="destructive" @tap="rejectRun" />
                    </native:row>
                @elseif (($receipt['decision'] ?? null) !== null)
                    <native:text class="text-base text-theme-on-surface">Decision: {{ (string) $receipt['decision'] }}</native:text>
                @endif

                @if ($landRequest !== [])
                    <native:column class="w-full gap-2">
                        <native:text class="text-sm font-bold text-theme-on-surface">Land request</native:text>
                        @include('native.partials.land-status', ['request' => $landRequest])
                        @if ($this->awaitingLateOutcome())
                            <native:text ref="land-late-outcome" class="text-sm text-theme-on-surface-variant">Expired while landing. Waiting to hear whether it finished…</native:text>
                        @endif
                        @if ($this->canRetryLand())
                            <native:button label="Retry the land" variant="primary" icon="arrow.clockwise" class="w-full" @tap="retryLand" />
                        @endif
                        @if ($this->canSendBack())
                            <native:outlined-text-input label="Note for the new job (optional)" ref="send-back-note"
                                native:model.debounce.300ms="sendBackNote" multiline="true" min-lines="2" max-lines="8" />
                            <native:button label="Send back" variant="secondary" icon="arrow.uturn.backward" class="w-full" @tap="sendBackLand" />
                        @endif
                        @if ($this->mayConfirmLand())
                            <native:button label="Review the pin and confirm" variant="primary" icon="arrow.triangle.merge" @tap="reviewLandPin" />
                        @endif
                    </native:column>
                @elseif ($this->landed())
                    <native:text class="text-base font-bold text-theme-on-surface">Landed.</native:text>
                @elseif (($cliLand = $this->commandLineLandFailure()) !== null)
                    {{-- A `cs land` from the command line that did not land: read-only, nothing to tap. --}}
                    <native:column ref="cli-land" class="w-full gap-1">
                        <native:text ref="cli-land-heading" class="text-base font-bold text-theme-on-surface">{{ $cliLand['heading'] }}</native:text>
                        <native:text ref="cli-land-reason" class="text-sm text-theme-destructive">{{ $cliLand['reason'] }}</native:text>
                    </native:column>
                @endif

                @if ($sentBackJobId !== '')
                    <native:list-item ref="sent-back" headline="{{ $sentBackEarlier ? 'Your earlier Send back had arrived' : 'Sent back as a new job' }}" supporting="Open its lane"
                        trailingIcon="chevron.right" @navigate="'/lanes/' . $sentBackJobId" />
                @elseif ($sendBackUndelivered && ! $this->canSendBack())
                    <native:text ref="send-back-undelivered" class="text-base text-theme-on-surface">{{ \App\NativeComponents\Lane::SendBackUndelivered }}</native:text>
                    @if (trim($sendBackNote) !== '')
                        <native:text class="text-sm text-theme-on-surface-variant">Your note, kept here:</native:text>
                        <native:text ref="send-back-kept-note" class="font-mono text-sm text-theme-on-surface">{{ $sendBackNote }}</native:text>
                    @endif
                @endif

                @if ($this->canLand())
                    <native:button label="{{ $landRequest !== [] ? 'Land again' : 'Land' }}" variant="primary" icon="arrow.triangle.merge" class="w-full" @tap="requestLand" />
                @endif

                <native:list-item headline="Model" supporting="{{ $route['model'] !== '' ? $route['model'] : '—' }}" />
                @if ($route['reason'] !== '')
                    <native:list-item headline="Model routing" supporting="{{ $route['reason'] }}" />
                @endif
                <native:list-item headline="Where" supporting="{{ $this->where() }}" />
                <native:list-item headline="Machine" supporting="{{ (string) ($job['node'] ?? '—') }}" />
                @if ($run !== [])
                    <native:list-item headline="Check verdict" supporting="{{ (string) ($run['verdict'] ?? '—') }}" />
                @endif
                <native:list-item headline="Started" supporting="{{ \App\Native\When::relative($job['created_at'] ?? null) }}" />
                @if (($job['finished_at'] ?? null) !== null)
                    <native:list-item headline="Finished" supporting="{{ \App\Native\When::relative($job['finished_at']) }}" />
                @endif

                @if (count($attempts) > 1)
                    <native:text class="text-sm font-bold text-theme-on-surface mt-2">Jobs in this lane</native:text>
                    @foreach ($attempts as $number => $attempt)
                        @if ($attempt['job_id'] === $jobId)
                            <native:list-item native:key="attempt-{{ $attempt['job_id'] }}"
                                headline="#{{ $number + 1 }} {{ $attempt['phase'] !== '' ? $attempt['phase'] : 'job' }} (this one)"
                                supporting="{{ $attempt['state'] }}" />
                        @else
                            <native:list-item native:key="attempt-{{ $attempt['job_id'] }}"
                                headline="#{{ $number + 1 }} {{ $attempt['phase'] !== '' ? $attempt['phase'] : 'job' }}"
                                supporting="{{ $attempt['state'] }}"
                                trailingIcon="chevron.right"
                                @navigate="'/lanes/' . $attempt['job_id']" />
                        @endif
                    @endforeach
                @endif

                @if ($this->cancelState() !== '')
                    <native:text class="text-sm text-theme-on-surface-variant">Cancel: {{ $this->cancelState() }}</native:text>
                @endif
                @if ($this->canCancel())
                    <native:button label="{{ $this->cancelState() === 'applied' ? 'Cancel again to finish this job' : 'Cancel this job' }}" variant="destructive" class="w-full mt-4" @tap="cancelJob" />
                @endif
            @endif
        </native:column>
    </native:column>
</native:scroll-view>
