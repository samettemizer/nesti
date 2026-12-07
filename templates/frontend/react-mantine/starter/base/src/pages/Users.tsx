import { Alert, Badge, Box, Card, Group, LoadingOverlay, Pagination, Table, Text, Title } from '@mantine/core';
import { useEffect, useState } from 'react';

import { api } from '@/service/api';

type User = { id: number; name: string; email: string; created_at: string; roles?: string[] };
type Meta = { current_page: number; last_page: number; per_page: number; total: number };

const PER_PAGE = 10;

export default function Users() {
  const [rows, setRows] = useState<User[]>([]);
  const [lastPage, setLastPage] = useState(1);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    setLoading(true);
    setError('');
    api.get<{ data: User[]; meta: Meta }>(`/users?page=${page}&per_page=${PER_PAGE}`)
      .then((body) => {
        setRows(body.data);
        setLastPage(body.meta.last_page);
      })
      .catch((exc: Error) => setError(exc.message))
      .finally(() => setLoading(false));
  }, [page]);

  const hasRoles = rows.some((row) => Array.isArray(row.roles));

  return (
    <Card withBorder padding="lg">
      <Title order={3} mb="md">
        Users
      </Title>
      {error && (
        <Alert color="red" variant="light" mb="md">
          {error}
        </Alert>
      )}
      <Box pos="relative">
        <LoadingOverlay visible={loading} />
        <Table highlightOnHover>
          <Table.Thead>
            <Table.Tr>
              <Table.Th>ID</Table.Th>
              <Table.Th>Name</Table.Th>
              <Table.Th>Email</Table.Th>
              {hasRoles && <Table.Th>Roles</Table.Th>}
              <Table.Th>Created</Table.Th>
            </Table.Tr>
          </Table.Thead>
          <Table.Tbody>
            {rows.length === 0 && !loading ? (
              <Table.Tr>
                <Table.Td colSpan={hasRoles ? 5 : 4}>
                  <Text c="dimmed">No users found.</Text>
                </Table.Td>
              </Table.Tr>
            ) : (
              rows.map((row) => (
                <Table.Tr key={row.id} data-testid={`user-row-${row.id}`}>
                  <Table.Td>{row.id}</Table.Td>
                  <Table.Td>{row.name}</Table.Td>
                  <Table.Td>{row.email}</Table.Td>
                  {hasRoles && (
                    <Table.Td>
                      <Group gap={4}>
                        {row.roles?.map((role) => (
                          <Badge key={role} variant="light">
                            {role}
                          </Badge>
                        ))}
                      </Group>
                    </Table.Td>
                  )}
                  <Table.Td>{new Date(row.created_at).toLocaleDateString()}</Table.Td>
                </Table.Tr>
              ))
            )}
          </Table.Tbody>
        </Table>
      </Box>
      <Group justify="flex-end" mt="md">
        <Pagination total={lastPage} value={page} onChange={setPage} />
      </Group>
    </Card>
  );
}
