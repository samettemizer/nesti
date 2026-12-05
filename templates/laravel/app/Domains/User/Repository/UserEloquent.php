<?php

namespace App\Domains\User\Repository;

use App\Domains\User\Models\User;
use App\Domains\User\RepositoryContract\UserRepository;

class UserEloquent implements UserRepository
{
    public function __construct(private readonly User $model)
    {
    }

    public function findById(int $id): ?User
    {
        return $this->model->newQuery()->find($id);
    }

    public function findByEmail(string $email): ?User
    {
        return $this->model->newQuery()->where('email', $email)->first();
    }

    /**
     * @param  array<string, mixed>  $attributes
     */
    public function create(array $attributes): User
    {
        return $this->model->newQuery()->create($attributes);
    }
}
