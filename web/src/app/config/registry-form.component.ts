import {
  Component,
  EventEmitter,
  Input,
  OnChanges,
  OnDestroy,
  OnInit,
  Output,
  SimpleChanges,
} from '@angular/core';
import {
  AbstractControl,
  FormArray,
  FormControl,
  FormGroup,
  ReactiveFormsModule,
} from '@angular/forms';
import { NgTemplateOutlet } from '@angular/common';
import { LucidePlus, LucideTrash2 } from '@lucide/angular';
import type { Subscription } from 'rxjs';

import type { FieldDef, FormSection, KindFormSchema } from './registry-forms';
import { getByPath, setByPath, stableStringify } from './form-paths';
import { MarkdownEditorComponent } from './markdown-editor.component';

@Component({
  selector: 'app-registry-form',
  standalone: true,
  imports: [
    ReactiveFormsModule,
    NgTemplateOutlet,
    LucidePlus,
    LucideTrash2,
    MarkdownEditorComponent,
  ],
  styleUrl: './registry-form.component.css',
  templateUrl: './registry-form.component.html',
})
export class RegistryFormComponent implements OnInit, OnChanges, OnDestroy {
  @Input({ required: true }) schema!: KindFormSchema;
  @Input() payload: Record<string, unknown> = {};
  @Input() disabled = false;
  @Output() payloadChange = new EventEmitter<Record<string, unknown>>();
  @Output() invalidChange = new EventEmitter<boolean>();

  form = new FormGroup({});
  private subscription: Subscription | null = null;
  private applying = false;

  get sections(): FormSection[] {
    return this.schema?.sections ?? [];
  }

  ngOnInit(): void {
    this.rebuildForm(this.payload);
  }

  ngOnChanges(changes: SimpleChanges): void {
    if (!this.schema) {
      return;
    }
    if (changes['schema'] && !changes['payload']) {
      this.rebuildForm(this.payload);
      return;
    }
    if (changes['disabled'] && this.form) {
      if (this.disabled) {
        this.form.disable({ emitEvent: false });
      } else {
        this.form.enable({ emitEvent: false });
      }
    }
    if (changes['payload'] && changes['payload'].previousValue !== undefined) {
      const incoming = this.payload ?? {};
      const current = this.serialize().payload;
      if (stableStringify(incoming) !== stableStringify(current)) {
        this.rebuildForm(incoming);
      }
    }
  }

  ngOnDestroy(): void {
    this.subscription?.unsubscribe();
  }

  asArray(control: unknown): FormArray {
    return control as FormArray;
  }

  asGroup(control: unknown): FormGroup {
    return control as FormGroup;
  }

  asControl(control: unknown): FormControl {
    return control as FormControl;
  }

  controlFor(key: string): FormControl | FormArray | null {
    const controls = this.form.controls as Record<string, AbstractControl | undefined>;
    return (controls[key] as FormControl | FormArray | undefined) ?? null;
  }

  controlInGroup(group: FormGroup, key: string): FormControl | FormArray | null {
    const controls = group.controls as Record<string, AbstractControl | undefined>;
    return (controls[key] as FormControl | FormArray | undefined) ?? null;
  }

  itemTitle(field: FieldDef, group: FormGroup, index: number): string {
    const key = field.itemTitleKey;
    const controls = group.controls as Record<string, AbstractControl | undefined>;
    const value = key ? controls[key]?.value : null;
    if (value !== null && value !== undefined && String(value).trim()) {
      return String(value);
    }
    return `${field.label.replace(/s$/, '')} ${index + 1}`;
  }

  addItem(field: FieldDef, control: unknown): void {
    const array = control as FormArray;
    array.push(this.buildGroup(field.fields ?? [], this.defaultItemData(field.fields ?? [])));
    if (this.disabled) {
      this.form.disable({ emitEvent: false });
    }
    this.handleChange();
  }

  removeItem(control: unknown, index: number): void {
    const array = control as FormArray;
    array.removeAt(index);
    this.handleChange();
  }

  controlError(control: unknown): string | null {
    const errors = (control as FormControl | null)?.errors;
    if (!errors) return null;
    for (const key of ['json', 'number']) {
      if (typeof errors[key] === 'string') {
        return errors[key];
      }
    }
    return null;
  }

  private buildGroup(
    fields: FieldDef[],
    data: Record<string, unknown>,
  ): FormGroup {
    const group = new FormGroup({});
    for (const field of fields) {
      if (field.type === 'object-list') {
        const raw = getByPath(data, field.key);
        const items = Array.isArray(raw) ? raw : [];
        const array = new FormArray<FormGroup>([]);
        for (const item of items) {
          array.push(
            this.buildGroup(
              field.fields ?? [],
              item && typeof item === 'object'
                ? (item as Record<string, unknown>)
                : this.defaultItemData(field.fields ?? []),
            ),
          );
        }
        group.addControl(field.key, array);
      } else {
        group.addControl(
          field.key,
          new FormControl(this.toControlValue(field, getByPath(data, field.key))),
        );
      }
    }
    return group;
  }

  private rebuildForm(payload: Record<string, unknown>): void {
    this.subscription?.unsubscribe();
    this.applying = true;
    const data = structuredClone(payload ?? {});
    const fields = this.schema.sections.flatMap((section) => section.fields);
    this.form = this.buildGroup(fields, data);
    if (this.disabled) {
      this.form.disable({ emitEvent: false });
    }
    this.subscription = this.form.valueChanges.subscribe(() => this.handleChange());
    this.propagateInvalidState();
    this.applying = false;
  }

  private handleChange(): void {
    if (this.applying) {
      return;
    }
    const result = this.serialize();
    if (!result.valid) {
      this.invalidChange.emit(true);
      return;
    }
    this.invalidChange.emit(false);
    this.payloadChange.emit(result.payload);
  }

  private serialize(): { payload: Record<string, unknown>; valid: boolean } {
    this.applying = true;
    const payload = structuredClone(this.schema.defaults ?? {});
    let valid = true;
    const applyFields = (
      target: Record<string, unknown>,
      fields: FieldDef[],
      group: FormGroup,
    ) => {
      for (const field of fields) {
        const controls = group.controls as Record<string, AbstractControl | undefined>;
        const control = controls[field.key];
        if (!control) {
          continue;
        }
        if (field.type === 'object-list') {
          const array = control as FormArray;
          const items: Record<string, unknown>[] = [];
          for (const itemControl of array.controls) {
            const item: Record<string, unknown> = {};
            applyFields(item, field.fields ?? [], itemControl as FormGroup);
            items.push(item);
          }
          setByPath(target, field.key, items);
          continue;
        }
        const converted = this.fromControlValue(field, control as FormControl);
        if (!converted.valid) {
          valid = false;
          continue;
        }
        if (field.key === 'labels' && isEmptyObject(converted.value)) {
          delete target['labels'];
        } else {
          setByPath(target, field.key, converted.value);
        }
      }
    };
    applyFields(payload, this.schema.sections.flatMap((section) => section.fields), this.form);
    this.applying = false;
    return { payload, valid };
  }

  private propagateInvalidState(): void {
    const result = this.serialize();
    this.invalidChange.emit(!result.valid);
  }

  private toControlValue(field: FieldDef, value: unknown): unknown {
    switch (field.type) {
      case 'boolean':
        return Boolean(value);
      case 'number':
        return value === null || value === undefined ? '' : value;
      case 'list':
        return Array.isArray(value) ? value.join(', ') : '';
      case 'kv':
        if (value && typeof value === 'object' && !Array.isArray(value)) {
          return Object.entries(value as Record<string, unknown>)
            .map(([key, entry]) => `${key}=${entry ?? ''}`)
            .join('\n');
        }
        return '';
      case 'json':
        return JSON.stringify(
          value !== undefined ? value : (field.defaultValue ?? null),
          null,
          2,
        );
      case 'select':
        return value === null || value === undefined ? '' : String(value);
      default:
        return value === null || value === undefined ? '' : String(value);
    }
  }

  private fromControlValue(
    field: FieldDef,
    control: FormControl,
  ): { valid: boolean; value: unknown } {
    const raw = control.value;
    switch (field.type) {
      case 'boolean':
        return { valid: true, value: Boolean(raw) };
      case 'number': {
        if (raw === '' || raw === null || raw === undefined) {
          if (field.emptyAsNull) {
            clearControlError(control, 'number');
            return { valid: true, value: null };
          }
          control.setErrors({ ...(control.errors ?? {}), number: 'Enter a number' });
          return { valid: false, value: null };
        }
        const numeric = Number(raw);
        if (!Number.isFinite(numeric)) {
          control.setErrors({ ...(control.errors ?? {}), number: 'Enter a valid number' });
          return { valid: false, value: null };
        }
        clearControlError(control, 'number');
        return { valid: true, value: numeric };
      }
      case 'list': {
        const values = String(raw ?? '')
          .split(/[,\n]/)
          .map((entry) => entry.trim())
          .filter((entry) => entry.length > 0);
        if (values.length === 0 && field.emptyAsNull) {
          return { valid: true, value: null };
        }
        return { valid: true, value: values };
      }
      case 'kv': {
        const result: Record<string, string> = {};
        for (const line of String(raw ?? '').split('\n')) {
          const trimmed = line.trim();
          if (!trimmed || trimmed.startsWith('#')) {
            continue;
          }
          const separator = trimmed.indexOf('=');
          if (separator === -1) {
            result[trimmed] = '';
          } else {
            result[trimmed.slice(0, separator).trim()] = trimmed
              .slice(separator + 1)
              .trim();
          }
        }
        return { valid: true, value: result };
      }
      case 'json': {
        try {
          const parsed = JSON.parse(String(raw ?? ''));
          clearControlError(control, 'json');
          return { valid: true, value: parsed };
        } catch {
          control.setErrors({ ...(control.errors ?? {}), json: 'Invalid JSON' });
          return { valid: false, value: null };
        }
      }
      case 'select':
        if (field.emptyAsNull && (raw === '' || raw === null || raw === undefined)) {
          return { valid: true, value: null };
        }
        return { valid: true, value: String(raw ?? '') };
      default: {
        const text = raw === null || raw === undefined ? '' : String(raw);
        if (field.emptyAsNull && text === '') {
          return { valid: true, value: null };
        }
        return { valid: true, value: text };
      }
    }
  }

  private defaultItemData(fields: FieldDef[]): Record<string, unknown> {
    const result: Record<string, unknown> = {};
    for (const field of fields) {
      setByPath(result, field.key, this.defaultFieldValue(field));
    }
    return result;
  }

  private defaultFieldValue(field: FieldDef): unknown {
    switch (field.type) {
      case 'boolean':
        return false;
      case 'number':
        return null;
      case 'list':
        return [];
      case 'kv':
      case 'json':
        return field.defaultValue ?? (field.type === 'kv' ? {} : null);
      case 'select':
        return field.options?.[0]?.value ?? '';
      default:
        return '';
    }
  }
}

function isEmptyObject(value: unknown): boolean {
  return (
    value !== null &&
    typeof value === 'object' &&
    !Array.isArray(value) &&
    Object.keys(value as Record<string, unknown>).length === 0
  );
}

function clearControlError(control: FormControl, key: string): void {
  if (!control.errors || !(key in control.errors)) {
    return;
  }
  const rest = { ...control.errors };
  delete rest[key];
  control.setErrors(Object.keys(rest).length > 0 ? rest : null);
}
