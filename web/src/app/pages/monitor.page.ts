import { Component } from '@angular/core';

@Component({
  selector: 'app-monitor-page',
  styleUrl: './placeholder.page.css',
  template: `
    <section class="service-page">
      <header class="page-head">
        <p class="page-kicker">Service</p>
        <h1>Monitor</h1>
        <p class="page-copy">
          Run activity, pending approvals and control-plane health for this Brass instance.
        </p>
      </header>

      <section class="panel plan-panel">
        <div class="panel-heading">
          <h2 class="panel-title">Service scope</h2>
          <span class="panel-meta">phase 3</span>
        </div>
        <ul class="plan-list">
          <li><span class="plan-marker"></span>Active and recent runs with cancellation</li>
          <li><span class="plan-marker"></span>Pending approvals queue</li>
          <li><span class="plan-marker"></span>System health and reload errors</li>
          <li><span class="plan-marker"></span>Audit and ops feed</li>
          <li><span class="plan-marker"></span>Langfuse trace links</li>
        </ul>
      </section>

      <p class="service-note">
        The shell and local proxy are live. Monitor views are wired after the Config Console.
      </p>
    </section>
  `,
})
export class MonitorPage {}
