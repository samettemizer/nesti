---
title: Test-Driven Development (React + Mantine)
slug: tdd-mantine
source: nesti://skills/practices/react-mantine/tdd.md
adapted_from: "local skill library: tdd (origin unrecorded)"
triggers: tdd, test driven, red green refactor, test first, regression test, failing test, test coverage
frontend: react-mantine
replaces: tdd
---

# Test-Driven Development (React + Mantine)

*How to pair every Nesti change with tests that prove the issue's behaviour across PHPUnit, Vitest and Playwright. Adapted for Nesti from a local skill library (tdd, origin unrecorded).*

## The loop in a Nesti change

Nesti writes implementation and tests in one response; the sandbox gates (PHPUnit → OpenAPI → Vitest → Playwright) run afterwards. Red → green therefore becomes:

1. Derive the acceptance criteria from the issue text. Each criterion is one observable behaviour.
2. For each criterion, write the test that would fail against the current repository.
3. Write the minimal implementation that makes that test pass. No speculative features, no behaviour the issue does not name.
4. On a gate failure (its output is fed back), first check the test's interaction, async timing and stub/API contract. Fix the implementation when it violates the criterion; fix invalid test setup when it does not exercise that criterion. Never weaken, skip or delete a valid assertion to get green.

The retry prompt lists the previous attempt's change set. Re-emit every still-needed file,
including unchanged component and E2E files when only a test needs repair: omitting a file
deliberately reverts its change. Keep any required DELETE directives as well.

Work in vertical slices inside the single response: one criterion → its test → its code, then the next criterion. Do not write a block of generic tests for imagined behaviour.

A bug issue starts with a regression test named after the broken behaviour (`test_completed_tasks_are_excluded_from_overdue_list`), asserting the correct outcome, then the fix.

Expected values come from the issue or a worked example, never from the implementation. Refactoring beyond what the criterion needs is out of scope.

## Seams per layer

A seam is the public boundary where behaviour is observed without reaching inside. The plan's per-layer test cases are the agreed seams: the planner names them, the coder implements exactly those.

- **PHPUnit Feature** (`tests/Feature`): the HTTP seam. `use RefreshDatabase;`, data from model factories, `actingAs($user)` where the route needs auth, `getJson` / `postJson` / `putJson` / `deleteJson`, then `assertStatus`, `assertOk`, `assertCreated`, `assertNotFound`, `assertUnprocessable`, `assertJsonPath`, `assertJsonValidationErrors`.
- **PHPUnit Unit** (`tests/Unit`): a service or model method called directly with plain inputs.
- **Vitest** (`__tests__/<Name>.spec.tsx` beside the component under `<frontend>/src/`): component props in, rendered text and called handlers out, through the SPA's `test-utils`.
- **Playwright** (`<frontend>/e2e/<feature>.spec.ts`): one user-visible flow in the built SPA, signed in and with every API request stubbed through `e2e/support/session`.

Which layers a change needs:

- Backend-only: PHPUnit (Feature for routes, Unit for services). No `.tsx`/`.jsx`, no Vitest, no Playwright.
- Frontend-only: Vitest + Playwright. No new PHP code, no PHPUnit test.
- Both: every layer the change touches gets its test.

The OpenAPI layer is a gate, not a test you write: make `/api` routes inferable (typed FormRequest rules, JsonResource, a one-line PHPDoc per controller method). Never write a PHPUnit test that inspects the OpenAPI document.

## Good and bad tests: PHPUnit

Good: behaviour through the public interface, response contract first.

```php
<?php

namespace Tests\Feature;

use App\Models\User;
use Illuminate\Foundation\Testing\RefreshDatabase;
use Tests\TestCase;

class TaskStoreTest extends TestCase
{
    use RefreshDatabase;

    public function test_user_can_create_a_task(): void
    {
        $user = User::factory()->create();

        $this->actingAs($user)
            ->postJson('/api/tasks', ['title' => 'Write report'])
            ->assertCreated()
            ->assertJsonPath('data.title', 'Write report');

        $this->assertDatabaseHas('tasks', ['title' => 'Write report']);
    }

    public function test_title_is_required(): void
    {
        $this->actingAs(User::factory()->create())
            ->postJson('/api/tasks', [])
            ->assertUnprocessable()
            ->assertJsonValidationErrors(['title']);
    }
}
```

`assertDatabaseHas` is fine as a supplementary persistence check. The anti-pattern is asserting only the database while ignoring the response, or querying tables by hand instead of using the route.

Bad: tautological expected value, recomputed the way the code computes it.

```php
// BAD: passes by construction
$items = [10, 5];
$this->assertSame(array_sum($items), $service->total($items));

// GOOD: independent literal from the issue or a worked example
$this->assertSame(15, $service->total([10, 5]));
```

Red flags: mocking your own classes, testing private methods, asserting call counts or order, names that describe how instead of what, a test that breaks on a refactor with unchanged behaviour.

## Good and bad tests: Vitest

Render through the SPA's `test-utils` (its `render` wraps `MantineProvider`, `ModalsProvider` and `Notifications`) and assert on what a user sees and on the handlers the component calls.

```tsx
import { describe, expect, it, vi } from 'vitest';
import { render, screen, userEvent } from '../../../test-utils';
import TaskTable from '../TaskTable';

describe('TaskTable', () => {
    it('lists the given tasks', () => {
        render(<TaskTable tasks={[{ id: 1, title: 'Alpha task' }]} onRemove={() => {}} />);
        expect(screen.getByText('Alpha task')).toBeInTheDocument();
    });

    it('calls onRemove with the task id', async () => {
        const onRemove = vi.fn();
        render(<TaskTable tasks={[{ id: 1, title: 'Alpha task' }]} onRemove={onRemove} />);
        await userEvent.click(screen.getByTestId('remove-1'));
        expect(onRemove).toHaveBeenCalledWith(1);
    });
});
```

Bad: asserting Mantine's internal DOM shape (`.mantine-*` classes, counting every `tr` in a table). A table with zero rows still renders its empty-state row, so row counts lie. Add your own `data-testid` on elements you render and assert on text and roles instead. Never import `render` from `@testing-library/react` directly: every Mantine component requires `MantineProvider` in the tree, which only the `test-utils` wrapper supplies. Keep specs to behaviour the issue names.

Drive inputs the way a user does, with `userEvent` (`await userEvent.type(screen.getByLabelText('Title'), 'Alpha')`, `await userEvent.click(screen.getByRole('radio', { name: 'Done' }))`), never by calling a component's state setters. A Mantine `Select` opens its options list on click: click the input (`screen.getByRole('textbox', { name: 'Assignee' })`), then the option (`await userEvent.click(screen.getByRole('option', { name: 'Ann' }))`). Wait for asynchronous results with `findBy*` or `waitFor`, never a fixed sleep. Advance fake timers for debounce delays.

For a paginated API, use a fixed dataset and a URL-aware mock of the api module: select the requested
page from that dataset and keep `meta.total` and `meta.last_page` equal to the full server-filtered count.
Rendering, changing a filter and sorting can each request page 1 again. A queue of one-shot
responses followed by a default two-row response silently changes the dataset midway.
When filtering affects pagination, cover a matching set larger than one page: its total,
last-page contents, and reset to page 1 after the filter changes. Keep the expected rows
independent of the component's filtering implementation.

## Mock only at system boundaries

The real SQLite test database via `RefreshDatabase` is the default, not a mock. Never mock Eloquent models or your own services. Fake only what leaves the process:

- Outgoing HTTP: `Http::fake(['api.example.com/*' => Http::response(['ok' => true], 200)])`, then `Http::assertSent(fn ($request) => ...)` or `Http::assertNothingSent()`.
- Mail: `Mail::fake()` → `Mail::assertSent(OrderShipped::class)`, `Mail::assertNotSent(...)`.
- Notifications: `Notification::fake()` → `Notification::assertSentTo($user, OrderShipped::class)`.
- Jobs: `Queue::fake()` → `Queue::assertPushed(ShipOrder::class)`.
- Events: `Event::fake()` → `Event::assertDispatched(OrderShipped::class)`.
- Files: `Storage::fake('avatars')` → `Storage::disk('avatars')->assertExists($path)`.
- Time: `$this->travel(5)->days()`, `$this->travelTo(...)`, `$this->travelBack()`, `$this->freezeTime()`.

Assert the HTTP response first, then the faked side effect.

In Vitest, a component that calls the API gets a mock of the SPA's api module, never a live request:

```tsx
import { vi } from 'vitest';

vi.mock('@/service/api', () => ({
    api: { get: vi.fn().mockResolvedValue({ data: [{ id: 1, title: 'Alpha task' }] }) },
}));
```

Await the rendered result (`await screen.findByText('Alpha task')`) before asserting on it.

## Designing for testability

Pass external dependencies in; let Laravel's container resolve them through constructor injection.

```php
// Testable: the client is injected and configured from config/
class InvoiceSender
{
    public function __construct(private readonly BillingClient $billing)
    {
    }

    public function send(Invoice $invoice): bool
    {
        return $this->billing->createCharge($invoice->total);
    }
}

// Hard to test: builds its own client inside the method
public function send(Invoice $invoice): bool
{
    return (new BillingClient(config('services.billing.key')))->createCharge($invoice->total);
}
```

- Give the boundary class one method per external operation (`createCharge`, `refundCharge`) rather than one generic `request($method, $url)`; each test then fakes one shape with no conditional setup.
- Build boundary clients on Laravel's `Http` facade so `Http::fake()` covers them without a hand-written mock.
- Read credentials via `config()`, never `env()` outside config files.
- Keep controllers thin: validation in a FormRequest, logic in `app/Services` or model methods, so Unit tests reach the logic without HTTP.

## Playwright specifics

```js
import { expect, test } from '@playwright/test';
import { signIn, stubApi } from './support/session';

test('user sees their tasks', async ({ page }) => {
    await signIn(page);
    await stubApi(page, {
        'GET /api/tasks': { data: [{ id: 1, title: 'Buy milk', is_done: false }], meta: { total: 1 } },
    });
    await page.goto('/tasks');
    await expect(page.getByText('Buy milk', { exact: true })).toBeVisible();
});
```

- The sandbox builds the SPA and serves it with `vite preview` on `http://127.0.0.1:4173`; the Laravel API is not running and there is no database. `signIn(page)` seeds the session the way the app's own sign-in stores it and answers every unstubbed fetch/XHR with a logged 404; `stubApi(page, { 'GET /path': body | { status, json } })` answers the requests the page needs. Call `signIn`, then `stubApi`, then `page.goto`; fill the login form only in a spec about signing in. When `e2e/support/session.*` is absent, create it in the change with exactly those two exports.
- Read the API classes quoted in Existing Repository State: Resources define the stub bodies' shape, FormRequest validation the 422 bodies, and services/controllers pagination and ordering. Stub paths are the ones the SPA's HTTP client builds (its base URL may be absolute and need not end in `/api`). Preserve the API's order in expected rows unless the test explicitly changes sorting.
- Use precise locators: `getByRole('radio', { name: 'Done', exact: true })`, `getByTestId`, `getByText(..., { exact: true })`. A substring name can match both Done and Not done. Avoid selectors on Mantine's internal classes (`.mantine-*`).
- Rely on `expect(...).toBeVisible()` auto-waiting; never fixed sleeps.
- Register `page.waitForResponse` before the action that triggers it, then await the saved promise.
- One flow per test, named after the user-visible outcome.
