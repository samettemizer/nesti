<?php

namespace App\Http\Controllers;

use App\Http\Requests\StoreNoteRequest;
use App\Http\Resources\NoteResource;
use App\Models\Note;

class NoteController
{
    /** Store a note. */
    public function store(StoreNoteRequest $request): NoteResource
    {
        return new NoteResource(Note::create($request->validated()));
    }

    /** Show one note. */
    public function show(Note $note): NoteResource
    {
        return new NoteResource($note);
    }
}
