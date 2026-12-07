import { render as rtlRender } from '@testing-library/react';
import { MantineProvider } from '@mantine/core';
import { ModalsProvider } from '@mantine/modals';
import { Notifications } from '@mantine/notifications';
import type { ReactNode } from 'react';

export function render(ui: ReactNode) {
  return rtlRender(<>{ui}</>, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <MantineProvider env="test">
        <ModalsProvider><Notifications />{children}</ModalsProvider>
      </MantineProvider>
    ),
  });
}
