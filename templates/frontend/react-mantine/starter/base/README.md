# Admin Panel

A React 19 + Mantine 9 single-page app. It signs in against the Laravel API
(Sanctum tokens) and lists users.

## Requirements

Node 22.

## Commands

```sh
npm ci              # install the locked dependencies
npm run dev         # dev server; proxies /api to `php artisan serve` on :8000
npm run build       # production build into dist/
npm test            # Vitest component tests
npm run typecheck   # TypeScript check (the build does not run it)
npx playwright test # end-to-end tests against `vite preview`
```

## Signing in

Run `php artisan migrate` and `php artisan db:seed` in the Laravel app, then
sign in as `admin@example.com` / `password`.

## API origin

The app calls `/api/...` on its own origin. To reach an API on another origin,
set `VITE_API_BASE_URL` in `.env` (see `.env.example`), e.g.
`VITE_API_BASE_URL=https://api.example.com`.
