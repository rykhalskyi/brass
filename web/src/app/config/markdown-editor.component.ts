import { Component, EventEmitter, Input, Output } from '@angular/core';

import { renderMarkdown } from './markdown';

export type EditorPreviewMode = 'markdown' | 'code';

@Component({
  selector: 'app-markdown-editor',
  standalone: true,
  styles: [
    `
      :host {
        display: block;
      }

      .editor {
        border: 1px solid var(--line-strong);
        border-radius: var(--radius-control);
        background: var(--surface-2);
        overflow: hidden;
      }

      .toolbar {
        display: flex;
        flex-wrap: wrap;
        align-items: center;
        gap: 8px;
        padding: 6px 8px;
        border-bottom: 1px solid var(--line);
        background: var(--surface-3);
      }

      .mode-tabs {
        display: inline-flex;
        gap: 2px;
        padding: 2px;
        border: 1px solid var(--line);
        border-radius: 7px;
        background: var(--surface-1);
      }

      .mode-tab {
        height: 24px;
        padding: 0 9px;
        border: none;
        border-radius: 5px;
        background: transparent;
        color: var(--text-muted);
        font-size: 11.5px;
        cursor: pointer;
      }

      .mode-tab.is-active {
        background: var(--surface-3);
        color: var(--text-primary);
      }

      .counter {
        margin-left: auto;
        color: var(--text-muted);
        font-family: var(--font-mono);
        font-size: 11px;
      }

      .counter.is-over {
        color: #e8a69c;
      }

      textarea {
        display: block;
        width: 100%;
        min-height: 220px;
        padding: 10px;
        border: none;
        background: var(--surface-2);
        color: var(--text-primary);
        font-family: var(--font-mono);
        font-size: 12px;
        line-height: 1.55;
        resize: vertical;
      }

      textarea:focus {
        outline: none;
        background: var(--surface-3);
      }

      textarea:disabled {
        opacity: 0.65;
      }

      .preview {
        min-height: 220px;
        max-height: 520px;
        padding: 12px 14px;
        overflow: auto;
        color: var(--text-secondary);
        font-size: 13px;
        line-height: 1.6;
      }

      .code-preview {
        margin: 0;
        white-space: pre-wrap;
        overflow-wrap: anywhere;
        font-family: var(--font-mono);
        font-size: 12px;
        line-height: 1.55;
      }

      .empty {
        color: var(--text-muted);
        font-style: italic;
      }
    `,
  ],
  template: `
    <div class="editor">
      <div class="toolbar">
        <div class="mode-tabs" role="tablist" aria-label="Body editor mode">
          <button
            class="mode-tab"
            type="button"
            role="tab"
            [class.is-active]="mode === 'edit'"
            [attr.aria-selected]="mode === 'edit'"
            (click)="mode = 'edit'"
          >
            Edit
          </button>
          <button
            class="mode-tab"
            type="button"
            role="tab"
            [class.is-active]="mode === 'preview'"
            [attr.aria-selected]="mode === 'preview'"
            (click)="mode = 'preview'"
          >
            Preview
          </button>
        </div>
        <span class="counter mono" [class.is-over]="overLimit">
          {{ count }} chars{{ maxChars ? ' / ' + maxChars : '' }}
        </span>
      </div>

      @if (mode === 'edit') {
        <textarea
          [value]="value"
          [disabled]="disabled"
          [rows]="rows"
          spellcheck="false"
          (input)="onInput($event)"
        ></textarea>
      } @else {
        <div class="preview markdown-preview">
          @if (!value.trim()) {
            <span class="empty">Nothing to preview.</span>
          } @else if (previewMode === 'code') {
            <pre class="code-preview">{{ value }}</pre>
          } @else {
            <div [innerHTML]="previewHtml"></div>
          }
        </div>
      }
    </div>
  `,
})
export class MarkdownEditorComponent {
  @Input() value = '';
  @Input() disabled = false;
  @Input() rows = 12;
  @Input() maxChars?: number;
  @Input() previewMode: EditorPreviewMode = 'markdown';
  @Output() valueChange = new EventEmitter<string>();

  mode: 'edit' | 'preview' = 'edit';

  get count(): number {
    return this.value.length;
  }

  get overLimit(): boolean {
    return this.maxChars !== undefined && this.count > this.maxChars;
  }

  get previewHtml(): string {
    return renderMarkdown(this.value);
  }

  onInput(event: Event): void {
    this.valueChange.emit((event.target as HTMLTextAreaElement).value);
  }
}
