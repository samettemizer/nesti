import { createBrowserRouter } from 'react-router';

import AppLayout from '@/layout/AppLayout';
import Dashboard from '@/pages/Dashboard';
import NotFound from '@/pages/NotFound';
import Users from '@/pages/Users';
import Login from '@/pages/auth/Login';
import RequireAuth from '@/router/RequireAuth';

export const router = createBrowserRouter([
  {
    path: '/',
    element: (
      <RequireAuth>
        <AppLayout />
      </RequireAuth>
    ),
    children: [
      { index: true, element: <Dashboard /> },
      { path: 'users', element: <Users /> },
    ],
  },
  { path: '/auth/login', element: <Login /> },
  { path: '*', element: <NotFound /> },
]);
