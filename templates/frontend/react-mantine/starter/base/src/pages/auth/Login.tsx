import { Alert, Button, Center, Paper, PasswordInput, Stack, Text, TextInput, Title } from '@mantine/core';
import { useState, type FormEvent } from 'react';
import { Navigate, useNavigate, useSearchParams } from 'react-router';

import { useAuth } from '@/hooks/useAuth';
import { ApiError } from '@/service/api';

export default function Login() {
  // Checked once: a successful sign-in below navigates to the redirect target itself.
  const [signedIn] = useState(() => Boolean(localStorage.getItem('auth_token')));
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const { login } = useAuth();

  if (signedIn) return <Navigate to="/" replace />;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setLoading(true);
    setError('');
    try {
      await login(email, password);
      await navigate(params.get('redirect') ?? '/', { replace: true });
    } catch (exc) {
      setError(exc instanceof ApiError ? (exc.errors.email?.[0] ?? exc.message) : String(exc));
    } finally {
      setLoading(false);
    }
  }

  return (
    <Center mih="100vh" bg="gray.0">
      <Paper withBorder shadow="sm" radius="md" p="xl" w={420} maw="100%">
        <Title order={2} ta="center">
          Admin Panel
        </Title>
        <Text c="dimmed" ta="center" mb="lg">
          Sign in to continue
        </Text>
        <form onSubmit={submit}>
          <Stack>
            {error && (
              <Alert color="red" variant="light">
                {error}
              </Alert>
            )}
            <TextInput
              label="Email"
              type="email"
              autoComplete="username"
              placeholder="Email address"
              value={email}
              onChange={(event) => setEmail(event.currentTarget.value)}
            />
            <PasswordInput
              id="password"
              label="Password"
              autoComplete="current-password"
              placeholder="Password"
              value={password}
              onChange={(event) => setPassword(event.currentTarget.value)}
            />
            <Button type="submit" fullWidth loading={loading}>
              Sign In
            </Button>
          </Stack>
        </form>
      </Paper>
    </Center>
  );
}
