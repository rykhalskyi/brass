import { Component, OnInit, inject, signal } from '@angular/core';
import { NonNullableFormBuilder, ReactiveFormsModule, Validators } from '@angular/forms';
import { Router } from '@angular/router';
import { LucideArrowRight } from '@lucide/angular';

import { WorkspaceService } from '../api/workspace.service';
import { SessionService } from '../auth/session.service';

@Component({
  selector: 'app-login-page',
  imports: [ReactiveFormsModule, LucideArrowRight],
  styleUrl: './login.page.css',
  templateUrl: './login.page.html',
})
export class LoginPage implements OnInit {
  private readonly formBuilder = inject(NonNullableFormBuilder);
  private readonly session = inject(SessionService);
  private readonly workspace = inject(WorkspaceService);
  private readonly router = inject(Router);

  readonly submitting = signal(false);
  readonly error = signal<string | null>(null);

  readonly form = this.formBuilder.group({
    username: ['', Validators.required],
    password: ['', Validators.required],
  });

  private landingUrl(): string {
    return this.session.hasAdminRole() ? '/config' : '/chat';
  }

  async ngOnInit(): Promise<void> {
    await this.session.ensureLoaded();
    if (this.session.authenticated()) {
      await this.router.navigateByUrl(this.landingUrl());
    }
  }

  async submit(): Promise<void> {
    if (this.submitting()) {
      return;
    }
    if (this.form.invalid) {
      this.form.markAllAsTouched();
      return;
    }
    this.submitting.set(true);
    this.error.set(null);
    const { username, password } = this.form.getRawValue();
    try {
      await this.session.login(username, password);
      this.workspace.reset();
      await this.router.navigateByUrl(this.landingUrl());
    } catch (error) {
      this.error.set(error instanceof Error ? error.message : 'Sign in failed');
    } finally {
      this.submitting.set(false);
    }
  }
}
