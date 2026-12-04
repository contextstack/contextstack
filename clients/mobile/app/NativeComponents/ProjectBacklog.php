<?php

namespace App\NativeComponents;

use App\Client\DirectorClient;
use App\Client\Exceptions\DirectorRefused;
use App\Client\Exceptions\DirectorUnavailable;
use App\Client\Json;
use App\Native\AnswersNeedsYou;
use App\Native\Backlog;
use App\Native\DirectorScreen;
use App\Native\NeedsYou;
use Illuminate\View\View;
use Native\Mobile\Attributes\Poll;

/**
 * One project's backlog: what waits on you, then the items in priority order (open ones, or all). Choosing an item
 * shows it beside the list on an iPad and in its place on a phone, with the quick changes a phone is for: start,
 * done, drop, and clearing the owner blocker once you have answered. Each change is sent against the revision shown,
 * so a stale one is refused (409) and the backlog is fetched again. Each item's `actions` alone decides what it offers:
 * `start`, `done`, `reopen` and `drop` each its own status button, judged by the Director against the item as it is
 * now; `answer` its needs-you options and clearing the owner blocker. Reordering and full
 * editing (`edit`) stay on the desktop.
 */
class ProjectBacklog extends DirectorScreen
{
    use AnswersNeedsYou;

    public string $projectId = '';

    public string $projectName = '';

    /** @var array<string, array<string, mixed>> item id => item */
    public array $items = [];

    public bool $showClosed = false;

    public ?string $selected = null;

    public bool $loaded = false;

    public function mount(): void
    {
        $this->projectId = Json::string($this->param('id'));
        $this->selected = Json::nullableString($this->data('item'));
        $this->attempt(function (DirectorClient $director): void {
            $project = Json::record($director->get('projects/'.rawurlencode($this->projectId))['project'] ?? null);
            $this->projectName = Json::string($project['name'] ?? null, $this->projectId);
        });
        $this->refresh();
    }

    public function onResume(): void
    {
        $this->refresh();
    }

    /**
     * The fallback for the event stream: every 20 seconds while it is not live, every minute while it is.
     */
    #[Poll(20000)]
    public function poll(): void
    {
        if ($this->pollDue()) {
            $this->refresh();
        }
    }

    /**
     * This project's backlog items (and an item shown here that moved elsewhere), and the project itself.
     *
     * @param  array<string, mixed>  $data
     */
    protected function followsStream(string $name, array $data): bool
    {
        if ($name !== 'change') {
            return false;
        }

        return match ($data['kind'] ?? null) {
            'backlog_item' => (Json::record($data['record'] ?? null)['project_id'] ?? null) === $this->projectId
                || isset($this->items[Json::string($data['id'] ?? null)]),
            'project' => ($data['id'] ?? null) === $this->projectId,
            default => false,
        };
    }

    public function refresh(): void
    {
        $this->attempt(function (DirectorClient $director): void {
            $this->items = [];
            foreach (Backlog::ordered(Json::records($director->get($this->base())['items'] ?? null)) as $item) {
                $id = Json::string($item['item_id'] ?? null);
                if ($id !== '') {
                    $this->items[$id] = $item;
                }
            }
            $this->loaded = true;
        });

        if ($this->selected !== null && ! isset($this->items[$this->selected])) {
            $this->selected = null;
        }
    }

    /**
     * Press one of an item's needs-you options, against the revision shown.
     */
    public function choose(string $itemId, string $choice): void
    {
        $item = $this->items[$itemId] ?? null;
        if ($item === null || ! self::action($item, 'answer')
            || ! in_array($choice, array_column(NeedsYou::options(NeedsYou::ofBacklogItem($item)), 'id'), true)) {
            return;
        }
        $revision = $item['revision'] ?? null;
        $this->answerBacklog($this->projectId, $itemId, is_int($revision) ? $revision : 0, $choice);
    }

    public function toggleClosed(): void
    {
        $this->showClosed = ! $this->showClosed;
    }

    public function select(string $id): void
    {
        $this->selected = isset($this->items[$id]) ? $id : null;
    }

    public function closeDetail(): void
    {
        $this->selected = null;
    }

    /** The status each transition action submits (CLIENT-API.md "Project backlog and heartbeat"). */
    public const array StatusActions = ['now' => 'start', 'done' => 'done', 'next' => 'reopen', 'dropped' => 'drop'];

    /**
     * Whether any status button shows for this item.
     *
     * @param  array<string, mixed>  $item
     */
    public static function mayChangeStatus(array $item): bool
    {
        foreach (self::StatusActions as $action) {
            if (self::action($item, $action)) {
                return true;
            }
        }

        return false;
    }

    public function setStatus(string $id, string $status): void
    {
        $item = $this->items[$id] ?? null;
        $action = self::StatusActions[$status] ?? null;
        if ($item === null || $action === null || ! self::action($item, $action) || ($item['status'] ?? null) === $status) {
            return;
        }
        $this->update($id, ['status' => $status, 'revision' => $item['revision'] ?? null]);
    }

    /**
     * The owner answered: remove the owner blockers, and a blocked item with nothing else blocking it goes back to next.
     */
    public function clearOwnerBlocker(string $id): void
    {
        $item = $this->items[$id] ?? null;
        if ($item === null || ! self::action($item, 'answer')) {
            return;
        }
        $remaining = array_values(array_filter(Json::records($item['blocked_on'] ?? null), fn (array $blocker): bool => ($blocker['kind'] ?? null) !== 'owner'));
        $changes = ['blocked_on' => $remaining, 'revision' => $item['revision'] ?? null];
        if ($remaining === [] && ($item['status'] ?? null) === 'blocked') {
            $changes['status'] = 'next';
        }
        $this->update($id, $changes);
    }

    /**
     * @return list<array<string, mixed>>
     */
    public function shown(): array
    {
        return array_values(array_filter($this->items, fn (array $item): bool => $this->showClosed || in_array($item['status'] ?? 'next', Backlog::Open, true)));
    }

    /**
     * @return list<array<string, mixed>>
     */
    public function waitingOnYou(): array
    {
        return array_values(array_filter($this->items, fn (array $item): bool => in_array($item['status'] ?? 'next', Backlog::Open, true) && Backlog::waitsOnOwner($item)));
    }

    public function render(): View
    {
        return view('native.project-backlog', [
            'item' => $this->selected !== null ? ($this->items[$this->selected] ?? null) : null,
        ]);
    }

    /**
     * @param  array<string, mixed>  $changes
     */
    private function update(string $id, array $changes): void
    {
        try {
            $answer = $this->director()->write($this->base().'/'.rawurlencode($id).'/update', $changes, $this->keyFor('update:'.$id.':'.md5((string) json_encode($changes))));
        } catch (DirectorRefused $refused) {
            $this->answered('update:'.$id.':'.md5((string) json_encode($changes)));
            if ($refused->status === 409) {
                $this->refresh();
                $this->problem = 'This item changed since you opened it. It now shows as it is; make your change again if it still applies.';

                return;
            }
            $this->problem = $refused->explain();

            return;
        } catch (DirectorUnavailable $failure) {
            $this->problem = $this->sayLost($failure, 'the change may not have arrived', 'Trying again is safe.', fn () => $this->refresh());

            return;
        }

        $this->answered('update:'.$id.':'.md5((string) json_encode($changes)));

        $this->problem = '';
        $updated = Json::record($answer->body['item'] ?? null);
        if ($updated !== []) {
            $this->items[$id] = $updated;
        }
    }

    private function base(): string
    {
        return 'projects/'.rawurlencode($this->projectId).'/backlog';
    }
}
