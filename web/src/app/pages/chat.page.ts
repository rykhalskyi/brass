import { Component } from '@angular/core';

@Component({
  selector: 'app-chat-page',
  styleUrl: './placeholder.page.css',
  template: `
    <section class="service-page">
      <header class="page-head">
        <p class="page-kicker">Service</p>
        <h1>Chat</h1>
        <p class="page-copy">
          A native Brass conversation surface over the existing OpenAI-compatible endpoint.
        </p>
      </header>

      <section class="panel plan-panel">
        <div class="panel-heading">
          <h2 class="panel-title">Service scope</h2>
          <span class="panel-meta">phase 4</span>
        </div>
        <ul class="plan-list">
          <li><span class="plan-marker"></span>Conversation sidebar and history</li>
          <li><span class="plan-marker"></span>Streaming replies over /v1/chat/completions</li>
          <li><span class="plan-marker"></span>Agent, workflow and model picker</li>
          <li><span class="plan-marker"></span>Inline Approve and Deny actions</li>
          <li><span class="plan-marker"></span>Per-message Langfuse trace links</li>
        </ul>
      </section>

      <p class="service-note">
        Chat is the final service in the delivery order and reuses the same BFF session.
      </p>
    </section>
  `,
})
export class ChatPage {}
