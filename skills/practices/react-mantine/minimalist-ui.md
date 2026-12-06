---
title: Minimalist UI Direction (Mantine)
slug: minimalist-ui-mantine
source: nesti://skills/practices/react-mantine/minimalist-ui.md
adapted_from: "local skill library: minimalist-ui (origin unrecorded)"
triggers: minimalist, minimal ui, clean interface, editorial design, monochrome, flat design
frontend: react-mantine
replaces: minimalist-ui
---

# Minimalist UI Direction (Mantine)

_Adapted for Nesti from the local skill library's minimalist-ui (origin unrecorded). Apply only when the issue asks for a minimal/editorial look; otherwise frontend-design governs._

## Mapping onto Mantine 9

Warm monochrome canvas, near-black text, 1px `#EAEAEA` lines, flat surfaces, scarce pastels, serif headings over a sans body, wide whitespace. Use Mantine 9 components; never hand-roll a table, form, modal or accordion.

Never change `createTheme` (or the `src/theme.ts` the SPA's `MantineProvider` receives) for one page. Restyle through a scoped class, Mantine CSS variables and the Styles API:
- Feature-wide: `className="minimal"` on each restyled page component's root element; `.minimal` in the SPA's global stylesheet (the one `src/main.tsx` imports) overrides Mantine CSS variables (`--mantine-color-*`, `--mantine-radius-default`), inherited by every component inside with hover states intact.
- One instance: the Styles API, `classNames` keyed by a selector from the component doc's Styles API table and pointing at a CSS module class, or `styles` for an inline style: `<Card classNames={{ root: classes.tile }}>`.
- Modal and notifications render in a portal outside `.minimal`: give the instance its own look, Modal `classNames={{ content: classes.flat }}`, a notification `className: 'min-flat'` in `notifications.show`.

| Element | Mantine 9 | Treatment |
|---|---|---|
| Card, bento tile | `Card withBorder` (`Card.Section` for a header strip) | flat (no `shadow`), `radius="md"`, border `var(--mantine-color-default-border)` |
| Primary action | `Button color="dark"` | the theme's near-black `dark` filled, `radius="sm"` |
| Secondary action | `Button variant="default"` or `variant="outline"` | never a `shadow` |
| Status | `Badge` with `color` | colours remapped to pastels via `classNames` |
| FAQ | `Accordion` > `Accordion.Item` > `Accordion.Control` + `Accordion.Panel` | transparent, 1px dividers, `chevron={<IconPlus size={14} />}` |
| Table | `Table` (Nesti CRUD table pattern) | no `striped` or `withColumnBorders`; `verticalSpacing="xs"` if dense |
| Shortcut | `Kbd` | styled through `.minimal` |
| Icon | `@tabler/icons-react` (`<IconCheck size={16} />`) | already installed |

## Palette

Colour marks meaning; pastels only on badges, inline code, small icon backgrounds. Append to the SPA's global stylesheet, keeping every existing line. No theme change, no `src/main.tsx` change.

```css
:root {
    --min-canvas: #F7F6F3;  /* or #FFFFFF, #FBFBFA */
    --min-surface: #FFFFFF; /* cards; or #F9F9F8 */
    --min-border: #EAEAEA;  /* or rgba(0, 0, 0, 0.06) */
    --min-ink: #111111;     /* or #2F3437; never #000000 */
    --min-muted: #787774;
    --min-red-bg: #FDEBEC; --min-red-text: #9F2F2D;
    --min-blue-bg: #E1F3FE; --min-blue-text: #1F6C9F;
    --min-green-bg: #EDF3EC; --min-green-text: #346538;
    --min-yellow-bg: #FBF3DB; --min-yellow-text: #956400;
}
.minimal {
    --mantine-color-body: var(--min-surface);
    --mantine-color-text: var(--min-ink);
    --mantine-color-dimmed: var(--min-muted);
    --mantine-color-default-border: var(--min-border);
    --mantine-radius-default: 10px;
}
.min-badge-red { background: var(--min-red-bg); color: var(--min-red-text); }
.min-badge-blue { background: var(--min-blue-bg); color: var(--min-blue-text); }
.min-badge-green { background: var(--min-green-bg); color: var(--min-green-text); }
.min-badge-yellow { background: var(--min-yellow-bg); color: var(--min-yellow-text); }
.min-flat { box-shadow: none; border: 1px solid var(--min-border); }
```

Badges take the pastel through the Styles API: `<Badge classNames={{ root: 'min-badge-green' }}>Done</Badge>`.

## Typography

Serif display over plain sans carries the hierarchy; local faces only, no CDN fonts or font package.

```css
:root {
    --min-sans: 'SF Pro Display', 'Geist Sans', 'Helvetica Neue', 'Switzer', sans-serif;
    --min-serif: 'Lyon Text', 'Newsreader', 'Playfair Display', 'Instrument Serif', serif;
    --min-mono: 'Geist Mono', 'SF Mono', 'JetBrains Mono', monospace;
}
.minimal { background: var(--min-canvas); color: var(--min-ink); font-family: var(--min-sans); line-height: 1.6; }
.minimal h1, .minimal h2, .minimal blockquote {
    font-family: var(--min-serif); letter-spacing: -0.03em; line-height: 1.1;
}
.minimal code { font-family: var(--min-mono); }
.minimal kbd { font-family: var(--min-mono); border: 1px solid var(--min-border); border-radius: 4px; background: var(--min-canvas); }
.min-muted { color: var(--min-muted); }
.min-tag { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.05em; }
```

Secondary text: `<Text c="dimmed">` (mapped to `--min-muted` inside `.minimal`). Badges: `classNames={{ root: 'min-tag' }}`.

## Banned defaults

- Inter, Roboto, Open Sans.
- Another icon library (Lucide, Feather, Heroicons, Phosphor, Radix): `@tabler/icons-react` only.
- Heavy shadows: no `shadow="md"` / `"lg"` / `"xl"` on Card, Paper or Modal; Modal and notifications flattened with `min-flat`.
- Primary-coloured backgrounds on large elements or sections.
- Gradients (`variant="gradient"`), neon, glassmorphism (a faint navbar blur excepted).
- `radius="xl"` or full pills on cards, containers, primary buttons; pills are for Badges.
- Emojis anywhere, including alt text: use a Tabler icon or an inline SVG.
- "John Doe", "Acme Corp", "Lorem Ipsum": write contextual copy; demo rows come from seeders with Faker.
- "Elevate", "Seamless", "Unleash", "Next-Gen", "Game-changer", "Delve": write plainly.
- Runtime network assets: placeholder images, CDN fonts, remote icons.

## Execution in a Nesti change

- Plan (no code): per `.tsx` file, its Mantine components, where `className="minimal"` sits, any per-instance `classNames`/`styles`; the global stylesheet additions; Vitest and Playwright cases by behaviour. A pure restyle is frontend-only: no PHP.
- Code: the SPA's global stylesheet whole with existing lines intact; function components importing named exports per file (`import { Card } from '@mantine/core'`). A new page is a route in the SPA's existing router; never touch `MantineProvider`, `src/theme.ts` or `src/main.tsx`, never `createTheme` for the page, no npm package for fonts, icons or animation.
- Vitest: render through the SPA's `test-utils`; assert text, roles and called handlers with `screen` and `userEvent`, never classes, styles or colours. With an `IntersectionObserver` reveal hook, `vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })` before `render` (jsdom lacks it).
- Playwright: `getByRole`, `getByTestId`, `getByText(..., { exact: true })` on data stubbed through `stubApi` from e2e/support/session; no style assertions or animation waits (`opacity: 0` counts as visible).

## Layout with Mantine

Layout components and style props do layout only; colours, borders, radii and shadows of Mantine internals go through the `.minimal` variables or the Styles API, never global selectors on `.mantine-*` classes.
- Whitespace first: `py={96}` between sections, `py={128}` for a hero.
- Width: `<Container size="md" px="lg">` for reading columns, `size="lg"` for grids.
- Bento grid: asymmetric, e.g. `<Grid>` with one `<Grid.Col span={{ base: 12, md: 8 }}>` tile and smaller `span={{ base: 12, md: 4 }}` tiles.
- Card padding is the `padding` prop (`"lg"` to `"xl"`); do not pad again inside.
- Whitespace and type supply depth: no background textures, radial light spots or line patterns.

## Motion

Quiet, and only when the issue asks for it. Scroll entry uses an `IntersectionObserver` in a small hook that adds the change's own keyframe class; respect reduced motion.

```tsx
import { useEffect, useRef, useState } from 'react';

type Item = { id: number; title: string };

function RevealItem({ item, index }: { item: Item; index: number }) {
    const ref = useRef<HTMLDivElement>(null);
    const [shown, setShown] = useState(false);
    useEffect(() => {
        if (!ref.current) return;
        const observer = new IntersectionObserver(([entry]) => {
            if (entry.isIntersecting) { setShown(true); observer.disconnect(); }
        });
        observer.observe(ref.current);
        return () => observer.disconnect();
    }, []);
    return (
        <div ref={ref} className={shown ? 'min-reveal' : undefined}
            style={{ '--min-index': Math.min(index, 6) } as React.CSSProperties}>
            {item.title}
        </div>
    );
}

export function RevealList({ items }: { items: Item[] }) {
    return <>{items.map((item, index) => <RevealItem key={item.id} item={item} index={index} />)}</>;
}
```

```css
@keyframes min-rise { from { opacity: 0; transform: translateY(12px); } to { opacity: 1; transform: none; } }
.min-reveal { animation: min-rise 600ms cubic-bezier(0.16, 1, 0.3, 1) both; animation-delay: calc(var(--min-index, 0) * 80ms); }
.min-press:active { transform: scale(0.98); }
@media (prefers-reduced-motion: reduce) {
    .min-reveal { animation-duration: 1ms; animation-delay: 0ms; }
    .min-press:active { transform: none; }
}
```

- Never hide content again once it was revealed: content must not vanish when scrolled past.
- Animate `transform` and `opacity` only; `will-change` only while animating. Buttons may take `classNames={{ root: 'min-press' }}`.
- No ambient background blobs, parallax or `window` scroll listeners on app screens.

## Imagery

- No external placeholder services (picsum.photos, unsplash) or remote images: the app and the Playwright run must not depend on the network.
- Use an image already in `public/` by root-relative path, or none. Illustrations are inline SVG: a monochrome line drawing (`stroke="#111111"`) plus one offset shape filled with a pastel; decorative SVGs get `aria-hidden="true"`.
- Photos supplied by the issue: desaturated, warm, no overlays over content.
- Faux-OS window chrome only when the issue asks for a software mockup: 1px `var(--min-border)` frame, 10px radius, white top bar with three 10px `#EAEAEA` circles, no shadow.
