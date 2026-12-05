<?php

namespace App\Domains\User\RepositoryContract;

use App\Domains\User\Models\User;

/**
 * Data access for the User domain.
 *
 * stemizer/laravel-domain-repositories binds this contract to
 * App\Domains\User\Repository\UserEloquent automatically: inject the
 * contract, never the implementation, and never bind it by hand.
 */
interface UserRepository
{
    public function findById(int $id): ?User;

    public function findByEmail(string $email): ?User;

    /**
     * @param  array<string, mixed>  $attributes
     */
    public function create(array $attributes): User;
}
