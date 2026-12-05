<?php

return [

    /*
    |--------------------------------------------------------------------------
    | Default repository implementation driver
    |--------------------------------------------------------------------------
    |
    | App\Domains\Foo\RepositoryContract\FooRepository
    | => App\Domains\Foo\Repository\FooEloquent
    |
    | Or with a domain override:
    |
    | => App\Domains\Foo\Repository\FooAnotherOrm
    |
    */

    'default_driver' => 'Eloquent',

    /*
    |--------------------------------------------------------------------------
    | Default container binding method
    |--------------------------------------------------------------------------
    |
    | Recommended default: bind
    | Override per domain when singleton semantics are explicitly desired.
    |
    */

    'binding_options' => ['bind', 'singleton'],

    'default_binding' => 'bind',

    /*
    |--------------------------------------------------------------------------
    | Domain-specific overrides
    |--------------------------------------------------------------------------
    |
    | Keyed by domain name (the folder under app/Domains), each entry may set
    | 'driver' and 'binding'; domains without an entry use the defaults above.
    |
    */

    'domains' => [],

];
