---
title: Frontend Visual Design (Mantine)
slug: frontend-design-mantine
source: nesti://skills/practices/react-mantine/frontend-design.md
adapted_from: "local skill library: frontend-design (Apache-2.0)"
license: Apache-2.0 (practices/licenses/frontend-design.txt)
triggers: visual design, ui design, typography, color palette, design system, look and feel, redesign, visual hierarchy
frontend: react-mantine
replaces: frontend-design
---

# Frontend Visual Design (Mantine)

*Visual direction for a Nesti screen: where design decisions go, how to plan them, what to avoid. Adapted for Nesti from the `frontend-design` skill (Apache License 2.0, see practices/licenses/frontend-design.txt). Modified: retargeted to issue-driven Laravel 13 API + React 19 + Mantine 9 SPA screens; interactive and screenshot steps removed; Mantine theme placement and router registration added.*

## Where design decisions live in a Nesti app

- Build with Mantine 9 components, not hand-written markup: Table + Pagination (the Nesti CRUD table pattern), TextInput / Select / DatePickerInput / Checkbox / NumberInput, Button, Modal / `modals.openConfirmModal`, `notifications.show` / Alert, AppShell / NavLink / Breadcrumbs / Tabs. Import named exports per file (`import { Button } from '@mantine/core'`).
- The SPA's `src/main.tsx` keeps its `MantineProvider` (with the theme from `src/theme.ts`), `ModalsProvider`, `Notifications` and every existing import exactly as they are: never change `createTheme` for one feature. A new page is a route in the SPA's existing router (`src/router/index.tsx`) and, when the layout has a navbar menu, an entry in that menu; otherwise nobody can reach it. If the issue explicitly demands an app-wide theme change, the planner flags it as a risk in the plan instead of silently rewriting the setup.
- App-wide typography, colour CSS variables and keyframes go in the SPA's global stylesheet, the one `src/main.tsx` imports after `@mantine/core/styles.css`.
- Per-instance visuals: the Styles API (`classNames` / `styles` keyed by the selectors in the component doc's Styles API tables) with a CSS module (`Feature.module.css`) beside the component, or style props (`mt`, `p`, `c`, `fw`). Never target `.mantine-*` classes from global CSS.
- Layout with Mantine layout components (`Stack`, `Group`, `SimpleGrid`, `Grid`, `Container`) and their responsive style props.
- Icons: `@tabler/icons-react` is already installed (`leftSection={<IconCheck size={16} />}` on Button). No other icon library.
- Use Button `variant` (`filled`, `light`, `outline`, `default`) and `color` for emphasis rather than custom colours.
- A web font only when the issue's direction needs it: add an npm font package and `@import` it in the SPA's global stylesheet. Adding an npm dependency is allowed; rewriting vite.config.ts, vitest.config.js, vitest.setup.mjs or playwright.config.js is not. Never load fonts or images from external network hosts at runtime.

```tsx
import { Button } from '@mantine/core';
import { IconSend } from '@tabler/icons-react';
import classes from './PublishButton.module.css';

export function PublishButton() {
  return (
    <Button
      leftSection={<IconSend size={16} />}
      classNames={{ label: classes.label }}
      styles={{ root: { background: 'var(--app-accent)' } }}
    >
      Publish
    </Button>
  );
}
```

## Ground the design in the subject matter

The GitLab issue is the brief. Infer from the issue text and the existing app the subject, the audience and the screen's primary job; never ask anyone. The subject's industry, materials and vernacular are where distinctive choices come from: a booking screen for a climbing gym looks different from a ledger for accountants. Use the issue's real nouns and data throughout, not lorem ipsum.

Distinguish two kinds of screen:
- App screens (most issues): the primary task area leads. A list screen opens with its Table and its primary action Button, a form with its fields. No marketing hero, no stats banner, no decorative intro.
- Public pages (landing, about, pricing): the hero is what viewers see first. Open with the most characteristic thing in the subject's world. A big number with a small label, supporting stats and a gradient accent is the default treatment; use it only when it is truly the best option.

## Planning the design

The planner writes no code; it puts a compact token plan into the implementation plan, and the coder follows it:
- Colour: 4–6 named hex values, each mapped to where it lives (a CSS variable in the global stylesheet, a Styles API `styles` entry, or a Button `color`/`variant`).
- Type: typefaces and their roles (display, body, data), with the scale.
- Layout: one-sentence concept plus a small ASCII sketch; state alignment and the mobile behaviour.
- Principles: two or three lines on what makes this screen specific to its subject.

There are no screenshots: self-critique happens in the plan. Before finalising, check every part against the issue's own words and against the calibration list; if a part is what you would produce for any similar screen, revise it and note why.

When coding, watch selector specificity: a CSS module class and an element selector can cancel each other's padding or margin. Prefer the Styles API and style props over overriding Mantine's internal classes.

## Calibration: generated-looking defaults

Generated design currently clusters around these traits:
1. a warm cream background (near #F4F1EA) with a high-contrast serif display and a terracotta accent (near #D97757);
2. a near-black background with a single acid-green or vermilion accent;
3. a broadsheet layout with hairline rules, zero border-radius and dense newspaper columns;
4. the SaaS-card kit: content chopped into identical rounded cards, one radius on everything, the same soft grey shadow (rgba(0,0,0,.1)) under each, gradient washes as decoration;
5. template chrome regardless of subject: tracked-out all-caps eyebrows above every heading; meta strings joined with middle dots ('A · B · C'); 'WORD — fragment' labels; tinted near-black (#0B0B0B, #111) instead of black; a monospace face for small data labels; '→' appended to link and button text.

Each is legitimate for some briefs, but they are defaults, not choices. Where the issue pins down a visual direction, follow it exactly; the issue's own words win, including when it asks for one of these looks. Where it leaves an axis free, do not spend that freedom on a default.

## Typography and structure

Typography carries the personality. One family or two; if two, make them clearly distinct. Choose deliberately rather than by habit, and set a clear type scale with intentional weights and spacing (define it once as CSS variables in the global stylesheet). A headline's type treatment is part of the design, not a neutral vehicle.

Keep line length under 80 characters (a `ch`-based `maw` on the text container). Serif body text may run slightly longer and needs slightly more line-height than sans-serif.

Avoid the commonest tells of a generated page:
- accenting a single word in a headline (one word italic, bold or coloured);
- all-caps labels;
- unnecessary labels above content.

Visual structure is information. Borders, numbering, dividers and labels must encode something about the content, not decorate it. Numbered markers (01 / 02 / 03) only when the content really is a sequence, such as a stepped process or a timeline. In app screens, prefer Mantine's own structure (Table columns, Tabs, Card sections) over invented chrome.

## Motion

Use motion nobody triggered sparingly, only to draw attention. One orchestrated moment beats scattered effects; fade-and-slide-up on every section and hover transitions on every card read as generated. Motion that answers a person's action (opening a Modal, expanding an Accordion item, confirming with a notification) is welcome when it shows what changed; Mantine components already animate these.

For a scroll reveal, use an `IntersectionObserver` in a small hook that adds the change's own keyframe class, defined in the global stylesheet or the component's CSS module. Always respect reduced motion:

```css
@keyframes reveal-up { from { opacity: 0; transform: translateY(1rem); } to { opacity: 1; transform: none; } }
.reveal-enter { animation: reveal-up 400ms ease-out both; }
@media (prefers-reduced-motion: reduce) {
  .reveal-enter { animation: none; }
}
```

```tsx
import { useEffect, useRef, useState } from 'react';

export function useReveal<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (!ref.current) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) { setVisible(true); observer.disconnect(); }
    });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  return { ref, className: visible ? 'reveal-enter' : undefined };
}
```

## Restraint

Spend boldness in one place. Let one element be memorable, keep everything around it quiet, and cut decoration that does not serve the issue. Build to a quality floor without announcing it: responsive down to mobile, visible keyboard focus, reduced motion respected, sufficient contrast, a harmonious palette. Before finishing, remove one accessory.

## Writing in the interface

Words exist to make the screen easier to understand and use. Bring the same minimalism to copy as to spacing and colour.

Write from the user's perspective: name things by what users understand, not by how the system is built. A user manages notifications, not webhook config. Describe plainly what something does; specific beats clever.

Use active voice. A button says exactly what happens: "Save changes", not "Submit". An action keeps its name through the flow: a Button labelled "Publish" leads to a notification whose title says "Published" (`notifications.show({ title: 'Published', message: 'The post is live.' })`).

Failure and emptiness are moments for direction. Errors (Alert, a notification with `color: 'red'`, the `error` prop under a field) say what went wrong and how to fix it, without apology or vagueness. An empty Table's empty-state row invites the next action.

Keep the tone plain: sentence case, plain verbs, no filler. Each written element does one job.

## Testing a design change

- Vitest renders through the SPA's `test-utils` (`render`, `screen`, `userEvent`, which wrap `MantineProvider`) and asserts what a user sees: `screen.getByRole('button', { name: 'Publish' })`, `await screen.findByText('Published')`, called handlers. Never CSS classes, colours or Mantine's internal DOM shape.
- Playwright opens the page after `signIn` and `stubApi` from e2e/support/session (the API is not running; every request is stubbed) and asserts what a user sees: `getByRole('button', { name: 'Publish' })`, `getByText('Published', { exact: true })`, `getByTestId(...)`.
- Styling itself is not unit-tested. A purely visual change still ships a spec for the behaviour or copy the issue names.
