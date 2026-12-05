<?php

namespace Tests\Feature;

use App\Domains\User\Models\User;
use App\Domains\User\Repository\UserEloquent;
use App\Domains\User\RepositoryContract\UserRepository;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

class UserRepositoryTest extends TestCase
{
    use RefreshDatabase;

    public function test_the_contract_resolves_to_the_eloquent_repository(): void
    {
        $this->assertInstanceOf(UserEloquent::class, app(UserRepository::class));
    }

    public function test_the_repository_creates_and_finds_users(): void
    {
        $repository = app(UserRepository::class);

        $created = $repository->create([
            'name' => 'Ada Lovelace',
            'email' => 'ada@example.com',
            'password' => 'secret-password',
        ]);

        $this->assertTrue($created->is($repository->findById($created->id)));
        $this->assertTrue($created->is($repository->findByEmail('ada@example.com')));
        $this->assertNull($repository->findByEmail('missing@example.com'));
    }

    public function test_the_factory_builds_the_domain_user(): void
    {
        $this->assertInstanceOf(User::class, User::factory()->create());
    }
}
