<?php

namespace Tests\Feature;

use App\Models\Note;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

class NoteApiTest extends TestCase
{
    use RefreshDatabase;

    public function test_it_stores_a_note(): void
    {
        $this->postJson('/api/notes', ['title' => 'First', 'body' => 'Text'])
            ->assertCreated()
            ->assertJsonPath('data.title', 'First');

        $this->assertDatabaseCount('notes', 1);
    }

    public function test_it_requires_a_title(): void
    {
        $this->postJson('/api/notes', ['body' => 'Text'])
            ->assertUnprocessable()
            ->assertJsonValidationErrors(['title']);
    }

    public function test_it_shows_a_note(): void
    {
        $note = Note::create(['title' => 'First', 'body' => 'Text']);

        $this->getJson("/api/notes/{$note->id}")
            ->assertOk()
            ->assertJsonPath('data.body', 'Text');
    }
}
