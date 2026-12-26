import { Routes } from '@angular/router';

import { authGuard } from './auth/auth.guard';
import { ConfigLayoutComponent } from './pages/config-layout.component';
import { ShellComponent } from './shell/shell.component';

export const routes: Routes = [
  {
    path: 'login',
    title: 'Sign in · Brass Section',
    loadComponent: () => import('./pages/login.page').then((m) => m.LoginPage),
  },
  {
    path: '',
    canActivate: [authGuard],
    component: ShellComponent,
    children: [
      { path: '', pathMatch: 'full', redirectTo: 'config' },
      {
        path: 'config',
        component: ConfigLayoutComponent,
        children: [
          {
            path: '',
            pathMatch: 'full',
            title: 'Config · Brass Section',
            loadComponent: () =>
              import('./pages/config-overview.page').then((m) => m.ConfigOverviewPage),
          },
          {
            path: ':kindKey',
            title: 'Config · Brass Section',
            loadComponent: () =>
              import('./pages/config-list.page').then((m) => m.ConfigListPage),
          },
          {
            path: ':kindKey/:id',
            title: 'Record · Brass Section',
            loadComponent: () =>
              import('./pages/config-detail.page').then((m) => m.ConfigDetailPage),
          },
        ],
      },
      {
        path: 'monitor',
        title: 'Monitor · Brass Section',
        loadComponent: () => import('./pages/monitor.page').then((m) => m.MonitorPage),
      },
      {
        path: 'chat',
        title: 'Chat · Brass Section',
        loadComponent: () => import('./pages/chat.page').then((m) => m.ChatPage),
      },
    ],
  },
  { path: '**', redirectTo: 'config' },
];
