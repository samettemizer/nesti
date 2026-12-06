import { Card, Text, Title } from '@mantine/core';

import { useAuth } from '@/hooks/useAuth';

export default function Dashboard() {
  const { user } = useAuth();

  return (
    <Card withBorder padding="lg">
      <Title order={3}>Welcome{user ? `, ${user.name}` : ''}</Title>
      <Text c="dimmed" mt="xs">
        Pick a section from the menu to get started.
      </Text>
    </Card>
  );
}
