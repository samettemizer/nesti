import { Alert, Badge, Box, Card, Group, LoadingOverlay, Stack, Table, Text, Title } from '@mantine/core';
import { useEffect, useState } from 'react';

import { api } from '@/service/api';

type Row = Record<string, unknown> & { permissions?: string[] };

const HIDDEN = ['created_at', 'updated_at', 'permissions'];

// Roles may come from spatie or a project's own tables: columns follow the rows.
const columnsOf = (rows: Row[]) => Object.keys(rows[0] ?? {}).filter((key) => !HIDDEN.includes(key));

function RecordTable({ rows, loading, empty, withPermissions }: { rows: Row[]; loading: boolean; empty: string; withPermissions: boolean }) {
  const columns = columnsOf(rows);
  const showPermissions = withPermissions && rows.some((row) => Array.isArray(row.permissions));

  return (
    <Box pos="relative">
      <LoadingOverlay visible={loading} />
      <Table highlightOnHover>
        <Table.Thead>
          <Table.Tr>
            {columns.map((key) => (
              <Table.Th key={key}>{key}</Table.Th>
            ))}
            {showPermissions && <Table.Th>Permissions</Table.Th>}
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.length === 0 && !loading ? (
            <Table.Tr>
              <Table.Td colSpan={Math.max(columns.length, 1)}>
                <Text c="dimmed">{empty}</Text>
              </Table.Td>
            </Table.Tr>
          ) : (
            rows.map((row, index) => (
              <Table.Tr key={String(row.id ?? index)}>
                {columns.map((key) => (
                  <Table.Td key={key}>{String(row[key] ?? '')}</Table.Td>
                ))}
                {showPermissions && (
                  <Table.Td>
                    <Group gap={4}>
                      {row.permissions?.map((name) => (
                        <Badge key={name} variant="light">
                          {name}
                        </Badge>
                      ))}
                    </Group>
                  </Table.Td>
                )}
              </Table.Tr>
            ))
          )}
        </Table.Tbody>
      </Table>
    </Box>
  );
}

export default function Roles() {
  const [roles, setRoles] = useState<Row[]>([]);
  const [permissions, setPermissions] = useState<Row[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    Promise.all([api.get<{ data: Row[] }>('/roles'), api.get<{ data: Row[] }>('/permissions')])
      .then(([r, p]) => {
        setRoles(r.data);
        setPermissions(p.data);
      })
      .catch((exc: Error) => setError(exc.message))
      .finally(() => setLoading(false));
  }, []);

  return (
    <Stack gap="xl">
      {error && (
        <Alert color="red" variant="light">
          {error}
        </Alert>
      )}
      <Card withBorder padding="lg">
        <Title order={3} mb="md">
          Roles
        </Title>
        <RecordTable rows={roles} loading={loading} empty="No roles found." withPermissions />
      </Card>
      <Card withBorder padding="lg">
        <Title order={3} mb="md">
          Permissions
        </Title>
        <RecordTable rows={permissions} loading={loading} empty="No permissions found." withPermissions={false} />
      </Card>
    </Stack>
  );
}
