# Admin Panel

A Vue 3 + PrimeVue 5 single-page app built on the Sakai layout. It signs in
against the Laravel API through the backend's own sign-in routes.

## Requirements

Node 22.

## Commands

```sh
npm ci              # install the locked dependencies
npm run dev         # dev server; proxies /api to `php artisan serve` on :8000
npm run build       # production build into dist/
npm test            # Vitest component tests
npx playwright test # end-to-end tests against `vite preview`
```

## Signing in

`src/service/authProfile.js` holds the backend's sign-in API: the API prefix,
the login route and its request fields, where the token and the user sit in
the responses, and the current-user and logout routes. Sign in with an account
of the backend; update the file when its sign-in API changes.

## API origin

The app calls `<apiPrefix>/...` on its own origin, and the dev server proxies
only `/api`. When the API has no `/api` prefix, or lives on another origin, set
`VITE_API_BASE_URL` in `.env` (see `.env.example`), e.g.
`VITE_API_BASE_URL=http://127.0.0.1:8000`.

## Licence

MIT, see `LICENSE.md`. The layout is vendored from `primefaces/sakai-vue@ec6b6ef53ad4fa7f2861277f50f2d9e236c40372` and `primefaces/sakai-assets@eaa70ece4cfa9aeb8f60b36dce5a422b6bae8003` (the assets repository is covered by the same Sakai MIT licence).
