import { describe, expect, it, vi } from 'vitest';
import { render, screen, userEvent } from '../../../test-utils';
import { api } from '@/service/api';
import Users from '../Users';

vi.mock('@/service/api', () => ({
  api: {
    get: vi.fn().mockResolvedValue({
      data: [
        { id: 1, name: 'Admin', email: 'admin@example.com', created_at: '2026-01-01T00:00:00Z', roles: ['admin'] },
        { id: 2, name: 'Ann', email: 'ann@example.com', created_at: '2026-01-02T00:00:00Z', roles: ['viewer'] },
      ],
      links: {},
      meta: { current_page: 1, last_page: 3, per_page: 10, total: 25 },
    }),
  },
}));

describe('Users', () => {
  it('renders the emails, roles and pages of the API result', async () => {
    render(<Users />);
    expect(await screen.findByText('admin@example.com')).toBeInTheDocument();
    expect(screen.getByText('ann@example.com')).toBeInTheDocument();
    expect(screen.getByText('viewer')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: '3' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: '4' })).not.toBeInTheDocument();
  });

  it('requests the next server page', async () => {
    render(<Users />);
    await screen.findByText('admin@example.com');
    await userEvent.click(screen.getByRole('button', { name: '2' }));
    expect(vi.mocked(api.get)).toHaveBeenLastCalledWith('/users?page=2&per_page=10');
  });
});
