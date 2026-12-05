<?php

use Illuminate\Support\Facades\Route;

/*
|--------------------------------------------------------------------------
| Web Routes
|--------------------------------------------------------------------------
|
| This application serves only an API and renders no views: the user
| interface lives in a separate single-page application. GET / answers with
| JSON so health checks and the skeleton's ExampleTest work without views.
|
*/

Route::get('/', function () {
    return response()->json([
        'name' => config('app.name'),
        'status' => 'ok',
    ]);
});
