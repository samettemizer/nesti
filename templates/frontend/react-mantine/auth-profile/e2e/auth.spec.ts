import { expect, test, type Page } from '@playwright/test';
import { authProfile } from '../src/service/authProfile';

type Json = Record<string, unknown>;

const { apiPrefix, login, currentUser, user } = authProfile;

// Sets the dot path of target to value; '' merges value into target.
function put(target: Json, path: string, value: unknown): Json {
  if (path === '') return Object.assign(target, value);
  const keys = path.split('.');
  let node = target;
  for (const key of keys.slice(0, -1)) node = (node[key] ??= {}) as Json;
  node[keys[keys.length - 1]] = value;
  return target;
}

const account = put(put({}, user.nameField ?? 'name', 'Admin'), user.emailField ?? 'email', 'admin@example.com');
const shown = user.nameField ? 'Admin' : 'admin@example.com';

// Answers the SPA's fetch of an API path; a page navigation to the same path (an API without a prefix) passes.
async function stubApi(page: Page, path: string, answer: { status?: number; json: unknown }) {
  await page.route(
    (url) => url.pathname === apiPrefix + path,
    (route) => (['fetch', 'xhr'].includes(route.request().resourceType()) ? route.fulfill(answer) : route.fallback()),
  );
}

test('an unauthenticated visit lands on the login page', async ({ page }) => {
  await page.goto('/');
  await expect(page).toHaveURL(/\/auth\/login\?redirect=/);
  await expect(page.getByRole('button', { name: 'Sign In' })).toBeVisible();
});

test('signing in opens the dashboard with the user in the topbar', async ({ page }) => {
  const body = put({}, login.tokenPath, 'e2e-token');
  if (login.userPath !== null) put(body, login.userPath, account);
  await stubApi(page, login.path, { json: body });
  if (login.userPath === null && currentUser) {
    await stubApi(page, currentUser.path, { json: put({}, currentUser.userPath, account) });
  }
  await page.goto('/auth/login');
  await page.locator('#email').fill('admin@example.com');
  await page.locator('#password').fill('password');
  await page.getByRole('button', { name: 'Sign In' }).click();
  await expect(page).toHaveURL(/\/$/);
  await expect(page.getByTestId('topbar-user')).toHaveText(shown);
});

test('rejected credentials show the error', async ({ page }) => {
  await stubApi(page, login.path, {
    status: 422,
    json: { message: 'Invalid.', errors: { [login.identifierField]: ['These credentials do not match our records.'] } },
  });
  await page.goto('/auth/login');
  await page.locator('#email').fill('admin@example.com');
  await page.locator('#password').fill('wrong');
  await page.getByRole('button', { name: 'Sign In' }).click();
  await expect(page.getByText('These credentials do not match our records.')).toBeVisible();
});
