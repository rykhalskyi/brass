import {
  AfterViewInit,
  Component,
  ElementRef,
  Input,
  OnChanges,
  OnDestroy,
  Output,
  EventEmitter,
  SimpleChanges,
  ViewChild,
  signal,
} from '@angular/core';
import { tags } from '@lezer/highlight';
import { HighlightStyle, syntaxHighlighting } from '@codemirror/language';
import { yaml } from '@codemirror/lang-yaml';
import { EditorState } from '@codemirror/state';
import { EditorView } from '@codemirror/view';
import { basicSetup } from 'codemirror';

const yamlHighlight = HighlightStyle.define([
  { tag: [tags.propertyName, tags.definition(tags.propertyName)], color: '#f4ba5d' },
  { tag: [tags.string, tags.special(tags.string)], color: '#a9c28d' },
  { tag: [tags.number, tags.bool, tags.null], color: '#d9b48f' },
  { tag: [tags.comment, tags.lineComment], color: '#7c7667', fontStyle: 'italic' },
  { tag: [tags.punctuation, tags.separator], color: '#9d9787' },
  { tag: tags.atom, color: '#d9b48f' },
]);

const editorTheme = EditorView.theme(
  {
    '&': {
      color: '#eee9dc',
      backgroundColor: '#181815',
      height: '100%',
      fontSize: '12.5px',
    },
    '.cm-content': {
      fontFamily: '"IBM Plex Mono", ui-monospace, monospace',
      padding: '12px 0',
      caretColor: '#f9a825',
    },
    '.cm-scroller': {
      fontFamily: '"IBM Plex Mono", ui-monospace, monospace',
      lineHeight: '1.6',
    },
    '.cm-gutters': {
      backgroundColor: '#181815',
      color: '#6f6a5d',
      borderRight: '1px solid rgba(238, 232, 216, 0.08)',
    },
    '.cm-gutterElement': {
      padding: '0 12px 0 12px',
    },
    '.cm-activeLine': { backgroundColor: 'rgba(238, 232, 216, 0.035)' },
    '.cm-activeLineGutter': { backgroundColor: 'rgba(238, 232, 216, 0.04)' },
    '.cm-selectionBackground, &.cm-focused .cm-selectionBackground, ::selection': {
      backgroundColor: 'rgba(249, 168, 37, 0.18)',
    },
    '&.cm-focused': { outline: 'none' },
    '.cm-cursor, .cm-dropCursor': { borderLeftColor: '#f9a825' },
    '.cm-foldPlaceholder': {
      backgroundColor: '#27261f',
      border: '1px solid rgba(238, 232, 216, 0.15)',
      color: '#b9b3a2',
    },
  },
  { dark: true },
);

@Component({
  selector: 'app-code-editor',
  standalone: true,
  template: '<div #host class="editor-host"></div>',
  styles: [
    `
      :host {
        display: block;
        height: 100%;
      }

      .editor-host {
        height: 100%;
        overflow: hidden;
        border-radius: 10px;
      }

      .editor-host :global(.cm-editor) {
        height: 100%;
      }
    `,
  ],
})
export class CodeEditorComponent implements AfterViewInit, OnChanges, OnDestroy {
  @Input() value = '';
  @Input() readOnly = false;
  @Output() valueChange = new EventEmitter<string>();

  @ViewChild('host', { static: true }) private host!: ElementRef<HTMLDivElement>;
  private view: EditorView | null = null;
  private syncing = false;
  readonly ready = signal(false);

  ngAfterViewInit(): void {
    this.view = new EditorView({
      parent: this.host.nativeElement,
      state: EditorState.create({
        doc: this.value,
        extensions: [
          basicSetup,
          yaml(),
          syntaxHighlighting(yamlHighlight),
          editorTheme,
          EditorState.tabSize.of(2),
          EditorView.lineWrapping,
          EditorView.editable.of(!this.readOnly),
          EditorState.readOnly.of(this.readOnly),
          EditorView.updateListener.of((update) => {
            if (update.docChanged && !this.syncing) {
              const next = update.state.doc.toString();
              this.value = next;
              this.valueChange.emit(next);
            }
          }),
        ],
      }),
    });
    this.ready.set(true);
  }

  ngOnChanges(changes: SimpleChanges): void {
    if (!this.view) {
      return;
    }
    if (changes['value'] && this.value !== this.view.state.doc.toString()) {
      this.syncing = true;
      this.view.dispatch({
        changes: {
          from: 0,
          to: this.view.state.doc.length,
          insert: this.value,
        },
      });
      this.syncing = false;
    }
  }

  ngOnDestroy(): void {
    this.view?.destroy();
    this.view = null;
  }
}
