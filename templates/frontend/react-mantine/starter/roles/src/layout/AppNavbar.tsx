import { NavLink, Stack, Text } from '@mantine/core';
import { IconHome, IconShieldLock, IconUsers } from '@tabler/icons-react';
import { NavLink as RouterNavLink, useLocation } from 'react-router';

const menu = [
  {
    label: 'Home',
    items: [{ label: 'Dashboard', icon: IconHome, to: '/' }],
  },
  {
    label: 'Administration',
    items: [
      { label: 'Users', icon: IconUsers, to: '/users' },
      { label: 'Roles', icon: IconShieldLock, to: '/roles' },
    ],
  },
];

export default function AppNavbar({ onNavigate }: { onNavigate?: () => void }) {
  const { pathname } = useLocation();

  return (
    <Stack gap="lg">
      {menu.map((section) => (
        <Stack key={section.label} gap={4}>
          <Text size="xs" fw={700} c="dimmed" tt="uppercase">
            {section.label}
          </Text>
          {section.items.map(({ label, icon: Icon, to }) => (
            <NavLink
              key={to}
              component={RouterNavLink}
              to={to}
              label={label}
              leftSection={<Icon size={16} stroke={1.5} />}
              active={pathname === to || pathname.startsWith(to + '/')}
              onClick={onNavigate}
            />
          ))}
        </Stack>
      ))}
    </Stack>
  );
}
