import { Component, EventEmitter, Input, Output } from '@angular/core';

import type { Referrer } from '../config/dependencies.service';
import { KIND_LABELS } from '../config/registry-catalogue';

@Component({
  selector: 'app-confirm-delete-dialog',
  standalone: true,
  styleUrl: './dialogs.css',
  template: `
    <div class="dialog-backdrop" (click)="cancelled.emit()">
      <section
        class="dialog-panel"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="delete-dialog-title"
        (click)="$event.stopPropagation()"
      >
        <header class="dialog-head">
          <p class="dialog-kicker">Delete {{ kindLabel }}</p>
          <h2 id="delete-dialog-title">Delete {{ recordId }}</h2>
        </header>
        <p class="dialog-copy">
          This removes the record from the registry store and reloads the live registry. Type the
          resource ID to confirm.
        </p>

        <label class="dialog-field">
          <span class="dialog-label">Resource ID</span>
          <input
            type="text"
            [value]="confirmation"
            (input)="onInput($event)"
            [placeholder]="recordId"
            autocomplete="off"
            spellcheck="false"
            autofocus
          />
        </label>

        <footer class="dialog-actions">
          <button class="btn btn-ghost" type="button" (click)="cancelled.emit()" [disabled]="busy">
            Cancel
          </button>
          <button
            class="btn dialog-danger"
            type="button"
            (click)="confirmed.emit()"
            [disabled]="busy || confirmation !== recordId"
          >
            {{ busy ? 'Deleting…' : 'Delete record' }}
          </button>
        </footer>
      </section>
    </div>
  `,
})
export class ConfirmDeleteDialogComponent {
  @Input({ required: true }) kindLabel = '';
  @Input({ required: true }) recordId = '';
  @Input() busy = false;
  @Output() confirmed = new EventEmitter<void>();
  @Output() cancelled = new EventEmitter<void>();

  confirmation = '';

  onInput(event: Event): void {
    this.confirmation = (event.target as HTMLInputElement).value;
  }
}

@Component({
  selector: 'app-confirm-disable-dialog',
  standalone: true,
  styleUrl: './dialogs.css',
  template: `
    <div class="dialog-backdrop" (click)="cancelled.emit()">
      <section
        class="dialog-panel"
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="disable-dialog-title"
        (click)="$event.stopPropagation()"
      >
        <header class="dialog-head">
          <p class="dialog-kicker">Disable {{ kindLabel }}</p>
          <h2 id="disable-dialog-title">{{ recordId }}</h2>
        </header>
        <p class="dialog-copy">
          Disabling hides this record from live routing and reload. It stays in the registry store
          and can be re-enabled later.
        </p>

        @if (referrers.length > 0) {
          <div class="reference-warning" role="alert">
            <p class="warning-title">Referenced by {{ referrers.length }} record{{ referrers.length === 1 ? '' : 's' }}</p>
            <p class="warning-copy">
              Disabling a referenced item can break enabled agents or workflows. The API will
              reject the change while an enabled referrer depends on it.
            </p>
            <ul class="reference-list">
              @for (referrer of referrers; track referrer.kind + ':' + referrer.id) {
                <li>
                  <span class="mono">{{ kindLabelFor(referrer) }}:{{ referrer.id }}</span>
                  <span class="reference-state">{{ referrer.enabled ? 'enabled' : 'disabled' }}</span>
                </li>
              }
            </ul>
          </div>
        }

        <footer class="dialog-actions">
          <button class="btn btn-ghost" type="button" (click)="cancelled.emit()" [disabled]="busy">
            Cancel
          </button>
          <button
            class="btn dialog-warn"
            type="button"
            (click)="confirmed.emit()"
            [disabled]="busy"
          >
            {{ busy ? 'Disabling…' : 'Disable record' }}
          </button>
        </footer>
      </section>
    </div>
  `,
})
export class ConfirmDisableDialogComponent {
  @Input({ required: true }) kindLabel = '';
  @Input({ required: true }) recordId = '';
  @Input() referrers: Referrer[] = [];
  @Input() busy = false;
  @Output() confirmed = new EventEmitter<void>();
  @Output() cancelled = new EventEmitter<void>();

  kindLabelFor(referrer: Referrer): string {
    return KIND_LABELS[referrer.kind];
  }
}
