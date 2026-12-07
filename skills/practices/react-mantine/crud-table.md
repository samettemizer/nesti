---
title: CRUD Table (Mantine)
slug: nesti-crud-table
kind: pattern
source: nesti://skills/practices/react-mantine/crud-table.md
triggers: sortable table, row selection, crud table, data grid
frontend: react-mantine
---

# CRUD Table (Mantine)

*The one way a Nesti React SPA lists API records: Mantine `Table` + `Pagination`, server pages, sortable headers, row selection.*

## Contract

The Laravel endpoint returns `JsonResource::collection($paginator)`: `{data, links, meta: {current_page, last_page, per_page, total}}`. The SPA requests `?page=&per_page=&sort=<column>&direction=asc|desc`. When the backend has no sorting, sort only the current page on the client and record that under Constraints.

## Component

```tsx
import { useEffect, useState } from 'react';
import { Box, Checkbox, Group, LoadingOverlay, Pagination, Table, Text, UnstyledButton } from '@mantine/core';
import { api } from '@/service/api';

type Task = { id: number; title: string; due_date: string | null };
type Meta = { current_page: number; last_page: number; per_page: number; total: number };
type Column = 'title' | 'due_date';

const COLUMNS: { key: Column; label: string }[] = [
  { key: 'title', label: 'Title' },
  { key: 'due_date', label: 'Due date' },
];

export default function TaskTable() {
  const [rows, setRows] = useState<Task[]>([]);
  const [meta, setMeta] = useState<Meta>({ current_page: 1, last_page: 1, per_page: 10, total: 0 });
  const [page, setPage] = useState(1);
  const [sort, setSort] = useState<Column>('title');
  const [direction, setDirection] = useState<'asc' | 'desc'>('asc');
  const [selected, setSelected] = useState<number[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    setLoading(true);
    api.get(`/tasks?page=${page}&per_page=10&sort=${sort}&direction=${direction}`)
      .then((body) => { setRows(body.data); setMeta(body.meta); setSelected([]); })
      .finally(() => setLoading(false));
  }, [page, sort, direction]);

  const toggleSort = (column: Column) => {
    setDirection(column === sort && direction === 'asc' ? 'desc' : 'asc');
    setSort(column);
    setPage(1);
  };
  const allSelected = rows.length > 0 && selected.length === rows.length;

  return (
    <Box pos="relative">
      <LoadingOverlay visible={loading} />
      <Table highlightOnHover>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>
              <Checkbox aria-label="Select all rows" checked={allSelected}
                indeterminate={selected.length > 0 && !allSelected}
                onChange={() => setSelected(allSelected ? [] : rows.map((row) => row.id))} />
            </Table.Th>
            {COLUMNS.map(({ key, label }) => (
              <Table.Th key={key}
                aria-sort={sort === key ? (direction === 'asc' ? 'ascending' : 'descending') : 'none'}>
                <UnstyledButton onClick={() => toggleSort(key)}>{label}</UnstyledButton>
              </Table.Th>
            ))}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.length === 0 && !loading ? (
            <Table.Tr><Table.Td colSpan={3}><Text c="dimmed">No tasks yet.</Text></Table.Td></Table.Tr>
          ) : rows.map((row) => (
            <Table.Tr key={row.id} data-testid={`task-row-${row.id}`}>
              <Table.Td>
                <Checkbox aria-label={`Select ${row.title}`} checked={selected.includes(row.id)}
                  onChange={() => setSelected((ids) => ids.includes(row.id)
                    ? ids.filter((id) => id !== row.id) : [...ids, row.id])} />
              </Table.Td>
              <Table.Td>{row.title}</Table.Td>
              <Table.Td>{row.due_date ?? '—'}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      <Group justify="flex-end" mt="md">
        <Pagination total={meta.last_page} value={page} onChange={setPage} />
      </Group>
    </Box>
  );
}
```

## Vitest spec

```tsx
import { describe, expect, it, vi } from 'vitest';
import { render, screen, userEvent } from '../../../test-utils';
import { api } from '@/service/api';
import TaskTable from '../TaskTable';

vi.mock('@/service/api', () => ({
  api: { get: vi.fn().mockResolvedValue({
    data: [{ id: 1, title: 'Alpha task', due_date: null }],
    links: {}, meta: { current_page: 1, last_page: 3, per_page: 10, total: 21 },
  }) },
}));

describe('TaskTable', () => {
  it('sorts and pages through the API', async () => {
    render(<TaskTable />);
    expect(await screen.findByText('Alpha task')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Due date' }));
    expect(vi.mocked(api.get)).toHaveBeenLastCalledWith(expect.stringMatching(/^\/tasks\?.*sort=due_date/));
    await userEvent.click(screen.getByRole('button', { name: '2' }));
    expect(vi.mocked(api.get)).toHaveBeenLastCalledWith(expect.stringMatching(/^\/tasks\?page=2&/));
  });
});
```

## Playwright spec

```ts
import { expect, test } from '@playwright/test';
import { signIn, stubApi } from './support/session';

test('user pages through their tasks', async ({ page }) => {
  await signIn(page);
  await stubApi(page, {
    'GET /api/tasks': { data: [{ id: 1, title: 'Buy milk', due_date: null }],
      links: {}, meta: { current_page: 1, last_page: 2, per_page: 10, total: 11 } },
  });
  await page.goto('/tasks');
  await expect(page.getByTestId('task-row-1')).toContainText('Buy milk');
  await page.getByRole('button', { name: '2', exact: true }).click();
  await expect(page.getByTestId('task-row-1')).toBeVisible();
});
```

## Rules

- No `mantine-datatable`, `@tanstack/react-table`, AG Grid or any other grid package: Mantine `Table` + `Pagination` only.
- The server owns paging and sorting; sort columns come from a `Rule::in([...])` whitelist in the FormRequest.
- `data-testid` on rows you render; never assert on `.mantine-*` classes.
