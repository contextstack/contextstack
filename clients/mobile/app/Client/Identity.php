<?php

namespace App\Client;

/**
 * Who this device's credential acts for, from `GET me` (CLIENT-API.md §2): the member, the role and the capabilities
 * the Director advertises. Capabilities say eligibility only; the Director still checks each record, and its refusals
 * win. A `me` without `capabilities` offers no capability, and without `assignable_roles` or `invitable_roles` no
 * role: such a Director is too old for this app (`directorTooOld()`).
 */
final readonly class Identity
{
    /**
     * @param  list<string>|null  $capabilities  null when the Director does not send them (too old for this app)
     * @param  list<string>  $assignableRoles  roles this credential may give a member, as the Director says
     * @param  list<string>  $invitableRoles  roles this credential may invite with, as the Director says
     */
    public function __construct(
        public string $credentialId,
        public bool $owner,
        public ?string $memberId,
        public string $memberName,
        public ?string $role,
        public ?array $capabilities,
        public array $assignableRoles = [],
        public array $invitableRoles = [],
    ) {}

    /**
     * @param  array<string, mixed>  $me
     */
    public static function fromMe(array $me): self
    {
        $member = Json::record($me['member'] ?? null);
        $capabilities = is_array($me['capabilities'] ?? null) ? Json::strings($me['capabilities']) : null;

        return new self(
            credentialId: Json::string($me['credential_id'] ?? null),
            owner: ($me['owner'] ?? false) === true,
            memberId: Json::nullableString($member['id'] ?? null),
            memberName: Json::string($member['display_name'] ?? null),
            role: Json::nullableString($me['role'] ?? null),
            capabilities: $capabilities,
            assignableRoles: is_array($me['assignable_roles'] ?? null) ? Json::strings($me['assignable_roles']) : [],
            invitableRoles: is_array($me['invitable_roles'] ?? null) ? Json::strings($me['invitable_roles']) : [],
        );
    }

    /**
     * Whether `me` came without `capabilities`: the Director predates this app, and nothing is offered.
     */
    public function directorTooOld(): bool
    {
        return $this->capabilities === null;
    }

    /**
     * Whether the Director advertises this capability to this credential. Without `capabilities`, nothing is.
     */
    public function can(string $capability): bool
    {
        return $this->capabilities !== null && in_array($capability, $this->capabilities, true);
    }

    /**
     * Whether a record assigned to this member ID is this member's.
     */
    public function isMe(?string $memberId): bool
    {
        return $memberId !== null && $memberId !== '' && $memberId === $this->memberId;
    }

    public function roleWords(): string
    {
        return match ($this->role) {
            'owner' => 'Owner',
            'admin' => 'Admin',
            'member' => 'Member',
            'viewer' => 'Viewer',
            null => $this->owner ? 'Owner' : '',
            default => ucfirst($this->role),
        };
    }
}
