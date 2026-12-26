import { Injectable, signal } from '@angular/core';

export type NotificationTone = 'ok' | 'error' | 'info';

export interface NotificationMessage {
  id: number;
  tone: NotificationTone;
  text: string;
}

@Injectable({ providedIn: 'root' })
export class NotificationService {
  readonly current = signal<NotificationMessage | null>(null);
  private nextId = 1;
  private timer: ReturnType<typeof setTimeout> | null = null;

  notify(text: string, tone: NotificationTone = 'info'): void {
    if (this.timer) {
      clearTimeout(this.timer);
    }
    const message = { id: this.nextId++, tone, text };
    this.current.set(message);
    this.timer = setTimeout(() => {
      if (this.current()?.id === message.id) {
        this.current.set(null);
      }
    }, 5000);
  }

  dismiss(): void {
    if (this.timer) {
      clearTimeout(this.timer);
      this.timer = null;
    }
    this.current.set(null);
  }
}
