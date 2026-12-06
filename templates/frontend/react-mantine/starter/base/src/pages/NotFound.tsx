import { Button, Center, Stack, Text, Title } from '@mantine/core';
import { Link } from 'react-router';

export default function NotFound() {
  return (
    <Center mih="100vh">
      <Stack align="center" gap="sm">
        <Text c="blue" fw={700} size="xl">
          404
        </Text>
        <Title order={1}>Not Found</Title>
        <Text c="dimmed">Requested resource is not available.</Text>
        <Button component={Link} to="/">
          Go to Dashboard
        </Button>
      </Stack>
    </Center>
  );
}
