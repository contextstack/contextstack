<?php

namespace App\NativeComponents;

use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Json;
use App\Native\AnswersNeedsYou;
use App\Native\BrowserActions;
use App\Native\DirectorScreen;
use App\Native\NeedsYou;
use App\Native\ReleaseApprovals;
use App\Native\ShowsBrowserScreenshot;
use App\Native\When;
use Illuminate\View\View;
use Native\Mobile\Attributes\Poll;

/**
 * One conversation's thread (CLIENT-API.md §11): every turn with its reply, newest first so the latest reply and
 * the message box are what the screen opens on; post a message (queued behind a running turn, from any device),
 * stop the conversation or let it go on. Each control shows only when the conversation's `actions` offers it: `post`
 * the message box, `control` stop and go on, `archive`, `adopt`. The handlers are named stopConversation/resumeConversation because
 * NativeComponent::stop() ends the screen's run loop, and back() calls it: overriding it sent a conversation stop
 * on every back press and left the screen stuck. Each message keeps one Idempotency-Key until the Director has recorded it,
 * so sending again after a lost answer replays it instead of posting it twice.
 */
class Conversation extends DirectorScreen
{
    use AnswersNeedsYou;
    use ShowsBrowserScreenshot;

    public const MaxMessage = 200000;

    public string $conversationId = '';

    /** @var array<string, mixed> */
    public array $conversation = [];

    /** @var list<array<string, mixed>> newest first */
    public array $turns = [];

    public string $message = '';

    public string $notice = '';

    public string $postKey = '';

    public bool $loaded = false;

    /**
     * A browser action whose answer came back 409: read again, it is the record the Director now holds (expired when
     * its window had ended). [] otherwise.
     *
     * @var array<string, mixed>
     */
    public array $browserOutcome = [];

    /** The browser action approval an answer is on its way for, or ''. */
    private string $answeringBrowser = '';

    /** Archive was tapped and waits for the person to confirm it. */
    public bool $confirmingArchive = false;

    public function mount(): void
    {
        $this->conversationId = Json::string($this->param('id'));
        $this->postKey = DirectorClient::newKey();
        $this->refresh();
    }

    public function onResume(): void
    {
        $this->refresh();
    }

    /**
     * The fallback for the event stream: every 5 seconds while it is not live, or while a turn is still going (its
     * `waiting` is worked out when read and is not streamed); every minute otherwise. It checks the conversation
     * record and fetches the whole thread (every turn, always) only when the record's revision has moved.
     */
    #[Poll(5000)]
    public function poll(): void
    {
        if ($this->inProgress() || $this->pollDue()) {
            $this->refresh();
        }
    }

    /**
     * This conversation, its turns, summaries and jobs, and its runs' live output.
     *
     * @param  array<string, mixed>  $data
     */
    protected function followsStream(string $name, array $data): bool
    {
        if ($name === 'run_event') {
            return ($data['conversation_id'] ?? null) === $this->conversationId;
        }
        if ($name !== 'change') {
            return false;
        }
        if (($data['kind'] ?? null) === 'conversation') {
            return ($data['id'] ?? null) === $this->conversationId;
        }

        return in_array($data['kind'] ?? null, ['turn', 'summary', 'job'], true)
            && (Json::record($data['record'] ?? null)['conversation_id'] ?? null) === $this->conversationId;
    }

    /**
     * A turn can change without the conversation's revision moving, so the stream reads the whole thread.
     */
    protected function refreshFromStream(): void
    {
        $this->reloadNow();
    }

    public function refresh(): void
    {
        $this->attempt(function (DirectorClient $director): void {
            $path = 'conversations/'.rawurlencode($this->conversationId);
            if ($this->loaded) {
                $answer = $director->get($path);
                $conversation = Json::record($answer['conversation'] ?? $answer);
                if (($conversation['revision'] ?? null) === ($this->conversation['revision'] ?? null) && ! $this->inProgress()) {
                    return;
                }
            }
            $this->reload($director);
        });
    }

    /**
     * Fetch the whole thread, whatever the revision says (after this screen posts or stops).
     */
    private function reload(DirectorClient $director): void
    {
        $thread = $director->get('conversations/'.rawurlencode($this->conversationId).'/thread');
        $this->conversation = Json::record($thread['conversation'] ?? null);
        $turns = Json::records($thread['turns'] ?? null);
        usort($turns, fn (array $a, array $b): int => self::seq($b) <=> self::seq($a));
        $this->turns = $turns;
        $this->loadScreenshot($this->attention());
        $this->loaded = true;
    }

    /**
     * A turn still going: its `waiting` is worked out when read and moves no revision, so the thread is read again.
     */
    private function inProgress(): bool
    {
        foreach ($this->turns as $turn) {
            if (in_array($turn['state'] ?? null, ['queued', 'running', 'summarising'], true)) {
                return true;
            }
        }

        return false;
    }

    private function reloadNow(): void
    {
        $this->attempt(fn (DirectorClient $director) => $this->reload($director));
    }

    /**
     * Whether to offer the message box and Send: the conversation's `actions.post`.
     */
    public function mayPost(): bool
    {
        return self::action($this->conversation, 'post');
    }

    public function post(): void
    {
        if (! $this->mayPost()) {
            return;
        }
        $message = trim($this->message);
        if ($message === '') {
            $this->problem = 'Write a message first.';

            return;
        }
        if (strlen($message) > self::MaxMessage) {
            $this->problem = 'That message is too long to send.';

            return;
        }

        try {
            $answer = $this->director()->write('conversations/'.rawurlencode($this->conversationId).'/turns', ['message' => $message], $this->postKey);
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, 'the message may not have arrived', 'Sending again is safe.');

            return;
        } catch (DirectorRefused $refused) {
            if ($refused->is('idempotency_conflict')) {
                $this->postKey = DirectorClient::newKey();
            }
            $this->problem = $refused->explain();

            return;
        }

        $this->postKey = DirectorClient::newKey();
        $this->message = '';
        $this->problem = '';
        $this->notice = Json::string(Json::record($answer->body['turn'] ?? null)['state'] ?? null) === 'queued'
            ? 'Queued behind the current reply.'
            : '';
        $this->reloadNow();
    }

    public function stopConversation(): void
    {
        $this->control('stop', 'the stop may not have arrived');
    }

    public function resumeConversation(): void
    {
        $this->control('resume', 'the request to go on may not have arrived');
    }

    /**
     * The conversation's needs-you item, or [] when nothing waits (CLIENT-API.md §11.2, §11.7).
     *
     * @return array<string, mixed>
     */
    public function attention(): array
    {
        return Json::record($this->conversation['attention'] ?? null);
    }

    /**
     * Whether this credential may press one of the attention's options: the attention's `actions.answer`, for an
     * approval's choice or a backlog item's.
     */
    public function mayAnswer(): bool
    {
        return self::action($this->attention(), 'answer');
    }

    /**
     * Press an attention option: an approval's choice, or a backlog item's against the revision shown.
     */
    public function choose(string $choice): void
    {
        $attention = $this->attention();
        $links = NeedsYou::links($attention);
        if (! $this->mayAnswer() || ! in_array($choice, array_column($this->offeredOptions(), 'id'), true)) {
            return;
        }

        if (isset($links['approval'])) {
            $this->problem = '';
            $this->sendApprovalChoice($links['approval'], $choice);

            return;
        }
        $revision = $attention['revision'] ?? null;
        $this->answerBacklog(Json::string($attention['project_id'] ?? null), $links['backlog'] ?? '', is_int($revision) ? $revision : 0, $choice);
    }

    /**
     * The attention's options this screen offers: a browser action whose window has ended offers No-go only.
     *
     * @return list<array{id: string, label: string}>
     */
    public function offeredOptions(): array
    {
        $attention = $this->attention();
        $options = NeedsYou::options($attention);
        if (BrowserActions::is($attention) && BrowserActions::ended($attention)) {
            $options = array_values(array_filter($options, fn (array $option): bool => $option['id'] !== 'go'));
        }

        return $options;
    }

    /**
     * Whether the attention links a hosted install or rollback approval.
     */
    public function releaseAttention(): bool
    {
        $attention = $this->attention();

        return ReleaseApprovals::isRelease(['kind' => $attention['kind'] ?? null]);
    }

    /**
     * Who the thread runs under: the hosted lead's sponsor and the member its work is attributed to.
     */
    public function sponsorship(): string
    {
        $parts = [];
        $sponsor = Json::nullableString($this->conversation['sponsor_member_id'] ?? null);
        if ($sponsor !== null) {
            $parts[] = 'Sponsored by '.$this->nameOn($this->conversation, 'sponsor');
        }
        $responsible = Json::nullableString($this->conversation['responsible_member_id'] ?? null);
        if ($responsible !== null && $responsible !== $sponsor) {
            $parts[] = 'work attributed to '.$this->nameOn($this->conversation, 'responsible');
        }
        $paused = Json::string($this->conversation['paused_reason'] ?? null);
        if ($paused !== '') {
            $parts[] = self::pausedWords($paused);
        }

        return implode(' · ', $parts);
    }

    /**
     * A turn sent by another conversation (CLIENT-API.md "Peer messages"): who sent it, marked untrusted, or '' for
     * an ordinary turn. Its text is shown as plain text and carries no instructions or approvals.
     *
     * @param  array<string, mixed>  $turn
     */
    public static function peer(array $turn): string
    {
        $peer = Json::record($turn['peer'] ?? null);
        if ($peer === []) {
            return '';
        }
        $from = Json::string($peer['from_conversation'] ?? null);
        $title = Json::string($peer['from_title'] ?? null, $from);

        return 'Peer brief from '.$title.($from !== '' && $from !== $title ? ' ('.$from.')' : '').' · untrusted';
    }

    /**
     * Whether to offer adoption: the conversation's `actions.adopt`, for a caller with a member ID to adopt it as.
     */
    public function mayAdopt(): bool
    {
        return self::action($this->conversation, 'adopt') && $this->identity()?->memberId !== null;
    }

    /**
     * Adopt the conversation as its sponsor. It revokes the lead's current credentials.
     */
    public function adopt(): void
    {
        $me = $this->identity()?->memberId;
        if ($me === null || ! $this->mayAdopt()) {
            return;
        }
        $this->problem = '';

        try {
            $this->director()->put('conversations/'.rawurlencode($this->conversationId), ['sponsor_member_id' => $me], $this->keyFor('adopt:'.$me), 'PATCH');
        } catch (DirectorRefused $refused) {
            $this->answered('adopt:'.$me);
            $words = $this->refused($refused);
            if ($refused->status !== 401) {
                $this->reloadNow();
                $this->problem = $refused->status === 409 ? 'The Director refused the adoption: '.$refused->detail : $words;
            }

            return;
        } catch (DirectorUnavailable $failure) {
            $this->lost('adopt:'.$me, $failure);
            $this->problem = $this->sayLost($failure, 'the adoption may not have arrived', 'Adopting again is safe.', fn () => $this->reloadNow(), fresh: true);

            return;
        }

        $this->answered('adopt:'.$me);
        $this->problem = '';
        $this->reloadNow();
    }

    private function sendApprovalChoice(string $approvalId, string $choice): void
    {
        $this->browserOutcome = [];
        $this->answeringBrowser = BrowserActions::is($this->attention()) ? $approvalId : '';
        $this->answerApproval($approvalId, $choice);
        $this->answeringBrowser = '';
    }

    /**
     * A browser action answered after its window: the Director expired it in the same step. Show what it holds now.
     */
    protected function answerConflicted(): void
    {
        if ($this->answeringBrowser === '') {
            return;
        }
        try {
            $found = $this->director()->find('action-approvals/'.rawurlencode($this->answeringBrowser));
        } catch (DirectorRefused|DirectorUnavailable) {
            return;
        }
        $this->browserOutcome = $found === null ? [] : Json::record($found['action_approval'] ?? $found);
        if (($this->browserOutcome['status'] ?? null) === 'expired') {
            $this->problem = 'The decision window had ended, so the Director expired this request. Nothing was submitted.';
        }
    }

    /**
     * Whether to offer stop and go on: the conversation's `actions.control`.
     */
    public function drives(): bool
    {
        return self::action($this->conversation, 'control');
    }

    /**
     * Why a conversation is paused (`paused_reason`), in words.
     */
    public static function pausedWords(string $reason): string
    {
        return match ($reason) {
            'sponsor_ineligible' => 'Paused: its sponsor can no longer run work. An owner or admin can adopt it.',
            default => 'Paused: '.str_replace('_', ' ', $reason).'.',
        };
    }

    /**
     * Whether to offer archive and unarchive: the conversation's `actions.archive`.
     */
    public function mayArchive(): bool
    {
        return self::action($this->conversation, 'archive');
    }

    public function archived(): bool
    {
        return Json::string($this->conversation['archived_at'] ?? null) !== '';
    }

    /**
     * Archive asks first: the conversation leaves the lists and takes no messages until it is unarchived.
     */
    public function askArchive(): void
    {
        if ($this->mayArchive() && ! $this->archived()) {
            $this->problem = '';
            $this->confirmingArchive = true;
        }
    }

    public function cancelArchive(): void
    {
        $this->confirmingArchive = false;
    }

    public function archiveConversation(): void
    {
        $this->confirmingArchive = false;
        if ($this->mayArchive()) {
            $this->archiveState('archive', 'Archived. It no longer shows in Conversations, and takes messages again once unarchived.');
        }
    }

    public function unarchiveConversation(): void
    {
        if ($this->mayArchive()) {
            $this->archiveState('unarchive', 'Unarchived.');
        }
    }

    /**
     * `POST conversations/{id}/archive` or `/unarchive` (CLIENT-API.md §11.8), keyed until the Director answers.
     */
    private function archiveState(string $action, string $done): void
    {
        $key = $action.':'.$this->conversationId;
        try {
            $this->director()->write('conversations/'.rawurlencode($this->conversationId).'/'.$action, [], $this->keyFor($key));
        } catch (DirectorUnavailable $failure) {
            $this->lost($key, $failure);
            $this->problem = $this->sayLost($failure, 'the change may not have arrived', 'Trying again is safe.', fn () => $this->reloadNow(), fresh: true);

            return;
        } catch (DirectorRefused $refused) {
            $this->answered($key);
            $words = $this->refused($refused);
            if ($refused->status !== 401) {
                $this->reloadNow();
                $this->problem = $words;
            }

            return;
        }

        $this->answered($key);
        $this->problem = '';
        $this->notice = $done;
        $this->reloadNow();
    }

    public function held(): bool
    {
        return ($this->conversation['held'] ?? false) === true || ($this->conversation['state'] ?? null) === 'held';
    }

    public function title(): string
    {
        $title = Json::string($this->conversation['title'] ?? null);
        if ($title !== '') {
            return $title;
        }

        return ($this->conversation['lead'] ?? false) === true ? 'Lead' : 'Conversation';
    }

    public function subtitle(): string
    {
        $parts = array_filter([
            Json::string($this->conversation['model'] ?? null),
            Conversations::stateWords(Json::string($this->conversation['state'] ?? null)),
        ]);

        return implode(' · ', $parts);
    }

    /**
     * What sits under a turn's message: the reply, or what is happening instead.
     *
     * @param  array<string, mixed>  $turn
     */
    public static function answer(array $turn): string
    {
        $state = Json::string($turn['state'] ?? null);
        $detail = Json::string($turn['detail'] ?? null);
        $waiting = self::waiting($turn);
        if ($waiting !== '' && in_array($state, ['queued', 'running', 'summarising'], true)) {
            return $waiting;
        }

        return match ($state) {
            'done' => Json::string($turn['reply'] ?? null, '(no reply text)'),
            'queued' => 'Queued: it starts when the reply before it is done.',
            'summarising' => 'Waiting while earlier turns are summarised.',
            'running' => 'Replying…',
            'stopped' => $detail === '' || str_contains(strtolower($detail), "person's request") ? 'You stopped this turn.' : 'Stopped: '.$detail,
            'error' => 'Failed.'.($detail !== '' ? ' '.$detail : ''),
            default => $state,
        };
    }

    /**
     * What a turn is waiting on, from the Director's derived `waiting` (CLIENT-API.md §11.2), or '' when nothing:
     * its machine has not picked the job up, or the job is held.
     *
     * @param  array<string, mixed>  $turn
     */
    public static function waiting(array $turn): string
    {
        $waiting = Json::record($turn['waiting'] ?? null);

        return match (Json::string($waiting['reason'] ?? null)) {
            'node_not_pulled' => 'Waiting for '.Json::string($waiting['node'] ?? null, 'its machine').' to pick this up'
                .(Json::string($waiting['node_last_seen'] ?? null) !== '' ? ' (last heard from '.When::relative($waiting['node_last_seen']).')' : '').'…',
            'held' => Json::string($waiting['detail'] ?? null) === 'sponsor_ineligible'
                ? 'Paused: this conversation\'s sponsor can no longer run work. An owner or admin can adopt it.'
                : 'Held: '.Json::string($waiting['detail'] ?? null, 'the Director is holding this job').'.',
            default => '',
        };
    }

    /**
     * @param  array<string, mixed>  $turn
     */
    public static function failed(array $turn): bool
    {
        return in_array($turn['state'] ?? null, ['error', 'stopped'], true);
    }

    /**
     * @param  array<string, mixed>  $turn
     */
    public static function sender(array $turn): string
    {
        $peer = self::peer($turn);
        if ($peer !== '') {
            return $peer;
        }

        return Json::string($turn['posted_by_name'] ?? null, 'You');
    }

    public function render(): View
    {
        return view('native.conversation');
    }

    private function control(string $action, string $mayNot): void
    {
        try {
            $this->director()->write('conversations/'.rawurlencode($this->conversationId).'/'.$action, [], DirectorClient::newKey());
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, $mayNot, reread: fn () => $this->reloadNow());

            return;
        } catch (DirectorRefused $refused) {
            $this->problem = $refused->explain();

            return;
        }

        $this->problem = '';
        $this->reloadNow();
    }

    /**
     * @param  array<string, mixed>  $turn
     */
    private static function seq(array $turn): int
    {
        $seq = $turn['seq'] ?? 0;

        return is_int($seq) ? $seq : 0;
    }
}
