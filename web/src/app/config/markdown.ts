/**
 * Small dependency-free Markdown renderer for skill/prompt previews.
 * Input is HTML-escaped first, then a limited Markdown subset is converted.
 */
export function renderMarkdown(source: string): string {
  const lines = escapeHtml(source.replace(/\r\n?/g, '\n')).split('\n');
  const html: string[] = [];
  let paragraph: string[] = [];
  let listItems: string[] = [];
  let orderedItems: string[] = [];
  let quoteLines: string[] = [];
  let codeLines: string[] = [];
  let inCode = false;
  let codeLanguage = '';

  const flushParagraph = () => {
    if (paragraph.length === 0) return;
    html.push(`<p>${inlineMarkdown(paragraph.join(' '))}</p>`);
    paragraph = [];
  };
  const flushLists = () => {
    if (listItems.length > 0) {
      html.push(`<ul>${listItems.map((item) => `<li>${inlineMarkdown(item)}</li>`).join('')}</ul>`);
      listItems = [];
    }
    if (orderedItems.length > 0) {
      html.push(
        `<ol>${orderedItems.map((item) => `<li>${inlineMarkdown(item)}</li>`).join('')}</ol>`,
      );
      orderedItems = [];
    }
  };
  const flushQuote = () => {
    if (quoteLines.length === 0) return;
    html.push(`<blockquote>${inlineMarkdown(quoteLines.join(' '))}</blockquote>`);
    quoteLines = [];
  };
  const flushBlocks = () => {
    flushParagraph();
    flushLists();
    flushQuote();
  };

  for (const line of lines) {
    const fence = line.match(/^```(.*)$/);
    if (fence) {
      if (inCode) {
        const langClass = codeLanguage.trim()
          ? ` class="language-${codeLanguage.trim().replace(/[^A-Za-z0-9_-]/g, '')}"`
          : '';
        html.push(`<pre><code${langClass}>${codeLines.join('\n')}</code></pre>`);
        codeLines = [];
        codeLanguage = '';
        inCode = false;
      } else {
        flushBlocks();
        inCode = true;
        codeLanguage = fence[1] ?? '';
      }
      continue;
    }
    if (inCode) {
      codeLines.push(line);
      continue;
    }
    if (!line.trim()) {
      flushBlocks();
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.*)$/);
    if (heading) {
      flushBlocks();
      const level = heading[1].length;
      html.push(`<h${level}>${inlineMarkdown(heading[2].trim())}</h${level}>`);
      continue;
    }
    const quote = line.match(/^&gt;\s?(.*)$/);
    if (quote) {
      flushParagraph();
      flushLists();
      quoteLines.push(quote[1]);
      continue;
    }
    const unordered = line.match(/^\s*[-*+]\s+(.*)$/);
    if (unordered) {
      flushParagraph();
      flushQuote();
      if (orderedItems.length > 0) {
        flushLists();
      }
      listItems.push(unordered[1]);
      continue;
    }
    const ordered = line.match(/^\s*\d+[.)]\s+(.*)$/);
    if (ordered) {
      flushParagraph();
      flushQuote();
      if (listItems.length > 0) {
        flushLists();
      }
      orderedItems.push(ordered[1]);
      continue;
    }
    flushQuote();
    if (listItems.length > 0 || orderedItems.length > 0) {
      flushLists();
    }
    paragraph.push(line.trim());
  }
  if (inCode) {
    html.push(`<pre><code>${codeLines.join('\n')}</code></pre>`);
  }
  flushBlocks();
  return html.join('\n');
}

function inlineMarkdown(text: string): string {
  const tokens: string[] = [];
  const stash = (html: string): string => {
    const token = `\uE000${tokens.length}\uE001`;
    tokens.push(html);
    return token;
  };

  let value = text.replace(/`([^`]+)`/g, (_match, code: string) => stash(`<code>${code}</code>`));
  value = value.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, (_match, label: string, url: string) => {
    const decoded = url.replace(/&amp;/g, '&');
    if (!/^(https?:\/\/|\/|#|mailto:)/i.test(decoded)) {
      return label;
    }
    return stash(
      `<a href="${url}" target="_blank" rel="noopener noreferrer">${applyEmphasis(label)}</a>`,
    );
  });
  value = applyEmphasis(value);

  for (let pass = 0; pass <= tokens.length; pass += 1) {
    const next = value.replace(/\uE000(\d+)\uE001/g, (_match, index: string) => {
      return tokens[Number(index)] ?? '';
    });
    if (next === value) break;
    value = next;
  }
  return value;
}

function applyEmphasis(text: string): string {
  let value = text;
  value = value.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  value = value.replace(/__([^_]+)__/g, '<strong>$1</strong>');
  value = value.replace(/(^|[^*])\*([^*]+)\*/g, '$1<em>$2</em>');
  value = value.replace(/(^|[^_])_([^_]+)_/g, '$1<em>$2</em>');
  value = value.replace(/~~([^~]+)~~/g, '<del>$1</del>');
  return value;
}

export function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
