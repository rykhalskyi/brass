import { TestBed } from '@angular/core/testing';

import {
  ConfirmChatDeleteDialogComponent,
  ConfirmDeleteDialogComponent,
  ConfirmRestoreDialogComponent,
} from './dialogs';

describe('ConfirmRestoreDialogComponent', () => {
  it('shows the target version and emits confirmed/cancelled', async () => {
    await TestBed.configureTestingModule({
      imports: [ConfirmRestoreDialogComponent],
    }).compileComponents();
    const fixture = TestBed.createComponent(ConfirmRestoreDialogComponent);
    fixture.componentRef.setInput('kindLabel', 'agent');
    fixture.componentRef.setInput('recordId', 'general_assistant');
    fixture.componentRef.setInput('version', 2);
    fixture.detectChanges();

    const text = fixture.nativeElement.textContent as string;
    expect(text).toContain('general_assistant → version 2');
    expect(text).toContain('Restore version 2');

    let confirmed = 0;
    let cancelled = 0;
    fixture.componentInstance.confirmed.subscribe(() => (confirmed += 1));
    fixture.componentInstance.cancelled.subscribe(() => (cancelled += 1));

    const buttons = fixture.nativeElement.querySelectorAll('button');
    buttons[0].click();
    expect(cancelled).toBe(1);
    buttons[1].click();
    expect(confirmed).toBe(1);
  });
});

describe('ConfirmDeleteDialogComponent', () => {
  it('shows referrer impact warnings before deletion', async () => {
    await TestBed.configureTestingModule({
      imports: [ConfirmDeleteDialogComponent],
    }).compileComponents();
    const fixture = TestBed.createComponent(ConfirmDeleteDialogComponent);
    fixture.componentRef.setInput('kindLabel', 'skill');
    fixture.componentRef.setInput('recordId', 'k8s-triage');
    fixture.componentRef.setInput('referrers', [
      { kind: 'agent', id: 'infrastructure_expert', enabled: true },
    ]);
    fixture.detectChanges();

    const text = fixture.nativeElement.textContent as string;
    expect(text).toContain('Referenced by 1 record');
    expect(text).toContain('infrastructure_expert');
  });
});

describe('ConfirmChatDeleteDialogComponent', () => {
  it('emits confirmed only when the delete action is clicked', async () => {
    await TestBed.configureTestingModule({
      imports: [ConfirmChatDeleteDialogComponent],
    }).compileComponents();
    const fixture = TestBed.createComponent(ConfirmChatDeleteDialogComponent);
    fixture.componentRef.setInput('conversationTitle', 'Old chat');
    fixture.detectChanges();

    let confirmed = 0;
    let cancelled = 0;
    fixture.componentInstance.confirmed.subscribe(() => (confirmed += 1));
    fixture.componentInstance.cancelled.subscribe(() => (cancelled += 1));

    const text = fixture.nativeElement.textContent as string;
    expect(text).toContain('Delete conversation');
    expect(text).toContain('Old chat');

    const buttons = [...fixture.nativeElement.querySelectorAll('button')] as HTMLButtonElement[];
    buttons.find((button) => button.textContent?.includes('Cancel'))?.click();
    expect(cancelled).toBe(1);
    expect(confirmed).toBe(0);

    buttons.find((button) => button.textContent?.includes('Delete chat'))?.click();
    expect(confirmed).toBe(1);
  });
});
