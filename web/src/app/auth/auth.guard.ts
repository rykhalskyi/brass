import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';

import { SessionService } from './session.service';

export const authGuard: CanActivateFn = async (_route, state) => {
  const session = inject(SessionService);
  const router = inject(Router);
  await session.ensureLoaded();
  if (!session.authenticated()) {
    return router.createUrlTree(['/login']);
  }
  const url = state.url || '/';
  if (!session.hasAdminRole()) {
    if (
      url === '/' ||
      url.startsWith('/config') ||
      url.startsWith('/monitor')
    ) {
      return router.createUrlTree(['/chat']);
    }
  } else if (url === '/') {
    return router.createUrlTree(['/config']);
  }
  return true;
};
