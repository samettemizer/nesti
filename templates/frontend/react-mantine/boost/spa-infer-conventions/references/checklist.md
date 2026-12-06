# Detection Checklist (React SPA)

Every dimension here is a genuine fork: React, Vite and Mantine offer two or more valid approaches, the app's choice changes what the next agent writes, and no active project tool can pick for you. Each item gives the fork, then a hint (a grep or dir to spot which side the app takes). Hints are only a start. Read the matched files, never record on a raw count. Rows tagged (architecture) are the highest-signal, so record presence and deliberate absence.

---

## K. Entry & app shell

1. Provider stack: every provider in `src/main.tsx` vs an `App.tsx` / `src/providers/*` wrapper.
   - Hint: read `src/main.*` and `src/App.*`; `ls src/providers`.
2. Mantine theme: `createTheme` in its own module vs inline on `MantineProvider`; custom colors, `defaultProps` and component `extend` overrides; color scheme handling.
   - Hint: grep `createTheme(`, `defaultColorScheme`, `useMantineColorScheme(`, `.extend(` in `src/`.
3. Mantine packages in use: `@mantine/modals`, `@mantine/notifications`, `@mantine/dates`, `@mantine/form`, `@mantine/spotlight` and whether their providers are mounted once.
   - Hint: `package.json` dependencies; grep `ModalsProvider`, `<Notifications`, `DatesProvider`.
4. Icons: `@tabler/icons-react` vs another icon set; size/stroke conventions.
   - Hint: grep `from '@tabler/icons-react'`, `from 'lucide-react'`, `size={` near icon usage.

## L. Components & composition

5. Component style: default vs named exports; `function` declarations vs arrow constants; props typed by `type` vs `interface`.
   - Hint: grep `export default function`, `export function`, `export const .* = (`, `Props = {`, `interface .*Props`.
6. Styling approach: Mantine style props vs CSS modules (`*.module.css`) vs the Styles API (`classNames` / `styles`) vs another library.
   - Hint: find `*.module.css`; grep `classNames={`, `styles={`, `className=`, `styled(`, `tailwind` in `src/` and `package.json`.
7. Custom hooks: location, `useX` naming and return shape (object vs tuple).
   - Hint: `ls src/hooks`; grep `export function use`, `export const use`.
8. Folder & file naming (architecture): naming language and casing (English vs other-language names; PascalCase vs kebab-case files); feature folders vs type folders.
   - Hint: `ls src` and its subfolders; compare file name casing in `src/components`.
9. Page vs component split (architecture): route-level pages in `src/pages` / `src/routes` vs components used directly as routes.
   - Hint: `ls src/pages src/routes`; read which components the router imports.

## M. Routing & state

10. Router shape: `createBrowserRouter` data router vs `<BrowserRouter>` + `<Routes>`; one route tree vs per-feature modules; `lazy` routes vs static imports; loaders/actions vs effects.
    - Hint: `ls src/router`; grep `createBrowserRouter(`, `<Routes`, `lazy:`, `loader:`, `action:`.
11. Navigation guards & auth: a guard component (`RequireAuth`) vs loaders that `redirect` vs per-page checks.
    - Hint: grep `RequireAuth`, `redirect(`, `<Navigate`, `auth_token` in `src/`.
12. State library: React state + context vs Zustand / Redux / Jotai; store naming and folder.
    - Hint: `package.json` dependencies; grep `createContext(`, `create(` from `zustand`, `configureStore(`.
13. State ownership (architecture): API data held in stores or a query cache (TanStack Query, SWR) vs fetched and kept in pages or hooks.
    - Hint: grep `useQuery(`, `useSWR(`, `useEffect(` next to `api.` calls; compare where HTTP calls are made.

## N. API layer & types

14. HTTP client: one wrapper around `fetch` vs a configured axios instance vs ad-hoc calls.
    - Hint: grep `axios.create(`, `import axios`, `fetch(` in `src/`.
15. Endpoint organisation (architecture): per-resource service modules vs one service file vs inline calls in components.
    - Hint: `ls src/service src/services src/api`; grep `.get('/`, `.post('/` in `src/pages` and `src/components`.
16. Auth token & error handling: where the bearer token is attached, 401 → sign-out/redirect, errors → notifications vs `Alert`.
    - Hint: grep `Authorization`, `401`, `auth:expired`, `notifications.show(` in `src/`.
17. Types location & API response typing: shared `src/types` vs co-located types; typed Laravel `data` / `meta` envelopes vs `any`.
    - Hint: `ls src/types`; grep `type .*Response`, `data:`, `meta:`, `: any` in the API layer.

## O. Forms & UX

18. Forms & validation: `@mantine/form` `useForm` vs react-hook-form / zod vs plain `useState` with 422 error mapping.
    - Hint: grep `useForm(`, `getInputProps(`, `react-hook-form`, `zod`, `setFieldError(`, `422` in `src/`.
19. Tables & lists: Mantine `Table` + `Pagination` vs a grid package; server vs client paging.
    - Hint: grep `<Table`, `<Pagination`, `mantine-datatable`, `@tanstack/react-table`, `per_page=` in `src/`.
20. User feedback: `notifications.show` vs `Alert` vs inline text; `modals.openConfirmModal` for destructive actions.
    - Hint: grep `notifications.show(`, `<Alert`, `openConfirmModal(` in `src/`.
21. UI language / i18n: hard-coded strings in one language vs `react-i18next` / `react-intl` keys.
    - Hint: grep `useTranslation(`, `t('`, `FormattedMessage`; read a few pages for the UI language.

## P. Testing & checks

22. Component tests: Vitest presence, spec location (`__tests__` vs co-located), a custom `render` with `MantineProvider` (`test-utils`) vs ad-hoc wrappers.
    - Hint: `package.json` scripts and devDependencies; find `*.spec.*` / `*.test.*` under `src/`; `ls test-utils`; grep `MantineProvider` in specs.
23. E2E: Playwright presence; API stubbed with `page.route` vs a real backend.
    - Hint: `ls e2e`; grep `page.route(` in `e2e/`.
24. Type-check gate: `tsc --noEmit` in the build script vs a separate `typecheck` script vs none; `strict` in `tsconfig`.
    - Hint: read the `build` / `typecheck` scripts in `package.json` and `compilerOptions.strict` in `tsconfig*.json`.

---

Genuine forks only. Give each dimension exactly one verdict: pattern, conflict, default, no-signal, tooling-owned, or already-recorded. The rows tagged (architecture) are where the highest-value rules come from.
