"use strict";

(function (root) {
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const plain = s => s.replace(/&(amp|lt|gt|quot|#39);/g, (_, c) => ({amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'"}[c]));
  const SAFE_URL = /^(https?:\/\/|mailto:)[^\s"'<>]+$/i;
  const FENCE = /^\s*```/, ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  const SPECIAL = /^\s*(```|#{1,6}\s|[-*+]\s|\d{1,9}[.)]\s|>)/;
  const DEEPEST = 12;
  const lead = l => l.length - l.trimStart().length;

  const HOST = /(?<![\p{L}\p{N}.-])((?:[\p{L}\p{N}-]+\.)+(?:\p{L}{2,}|xn--[a-z0-9-]+)|\d{1,3}(?:\.\d{1,3}){3}|localhost)(?![\p{L}\p{N}-])(:\d+)?([/?#][^\s]*)?/giu;
  const NO_DOMAIN = /\.(js|ts|jsx|tsx|json|toml|yaml|yml|txt|html|css|cfg|ini|csv|pdf|png|jpg|exe|go)$/i;
  const FILE_TOO = /\.(md|py|sh|rs|pl|cc|zip)$/i;   // endings of files that are also real domains
  const UNSEEN = /[\p{Cf}\u2800\u115f\u1160\u3164\uffa0]/gu, TURNED = /[\u202a-\u202e\u2066-\u2069]/;
  const PARTS = /(?<![\p{L}\p{N}-])([\p{L}\p{N}-]+)\u3002(?=([\p{L}\p{N}-]+))/gu, COMMON = /^(com|net|org|info|io|co|cn|jp|tw|hk|kr)$/i;
  // a browser reads this full stop as a dot, but it also ends sentences: only one that joins the parts of a name counts
  const wideDots = s => s.replace(PARTS, (m, a, b) =>
    COMMON.test(b) || (/[a-z0-9-]$/i.test(a) && /^[a-z0-9-]+$/.test(b)) ? `${a}.` : m);
  function bare(path) {   // a regex for the end of a string is quadratic in a long run of dots
    const p = path.replace(/[*_`]/g, "");
    let n = p.length;
    while (n && ").,;:!'\"\u2026/".includes(p[n - 1])) n--;
    return p.slice(0, n);
  }

  function realAddress(label, raw) {   // what to show beside a link whose text names another address, or none; "" when it is honest
    let u;
    try { u = new URL(raw); } catch { return raw; }
    const mail = u.protocol === "mailto:";
    const path = raw.replace(/^https?:\/\/[^/?#]*/i, "");
    const shown = mail ? raw.slice(7) : u.host + (u.pathname + u.search + u.hash).replace(/^\/$/, "");
    const text = wideDots(label.normalize("NFKC").replace(UNSEEN, "")).replace(/[*`]/g, "");
    if (!/[\p{L}\p{N}\p{S}]/u.test(text) || TURNED.test(label) || u.username || u.password) return shown;
    if (mail && text.toLowerCase().split(/[^\p{L}\p{N}_.+@-]+|\.(?=\s|$)/u).includes(raw.slice(7).split("?")[0].toLowerCase())) return "";
    for (const [, host, port, rest] of text.matchAll(HOST)) {
      if (NO_DOMAIN.test(host)) continue;
      if (FILE_TOO.test(host) && u.pathname.split("/").pop().endsWith(host)) continue;
      let h;
      try { h = new URL("http://" + host).hostname; } catch { return shown; }
      const same = h.replace(/^www\./, "") === u.hostname.replace(/^www\./, "") && !/(^|\.)xn--/.test(h)
        && (!port || port === ":" + (u.port || (u.protocol === "https:" ? 443 : 80)))
        && (!rest || bare(rest) === "" || bare(rest) === bare(path));
      if (mail || !same) return shown;
    }
    return "";
  }

  const emphasis = s => s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[^*\w])\*([^*\s][^*]*)\*(?!\w)/g, "$1<em>$2</em>")
    .replace(/(^|\W)_([^_\s][^_]*)_(?!\w)/g, "$1<em>$2</em>");

  function inline(text) {
    const codes = [];
    let s = esc(text).replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return `\u0000${codes.length - 1}\u0000`; });
    const links = [];  // held out whole like code, so emphasis outside a link never pairs with a marker inside it
    // a label holds no "[" and an address no "](", so each search ends where the next link could begin
    s = s.replace(/\[([^[\]]+)\]\(((?:(?!\]\()[^)\s])+)\)/g, (m, label, url) => {
      const raw = url.replace(/\u0000(\d+)\u0000/g, (_, i) => `\`${codes[Number(i)]}\``).replace(/&amp;/g, "&");
      if (!SAFE_URL.test(raw)) return m;
      const html = emphasis(label), seen = html.replace(/<\/?(?:strong|em)>/g, "").replace(/\u0000(\d+)\u0000/g, (_, i) => codes[Number(i)]);
      const real = realAddress(plain(seen), raw);
      links.push(`<a href="${esc(raw)}" rel="noopener noreferrer" target="_blank">${html}${real && ` <bdi class="to">(${esc(real)})</bdi>`}</a>`);
      return `\u0001${links.length - 1}\u0001`;
    });
    return emphasis(s).replace(/\u0001(\d+)\u0001/g, (_, i) => links[Number(i)])
      .replace(/\u0000(\d+)\u0000/g, (_, i) => `<code>${codes[Number(i)]}</code>`);
  }

  function cut(line, pad) {
    let n = 0;
    while (n < pad.length && line[n] === pad[n]) n++;
    return line.slice(n);
  }

  function list(lines, i, depth) {
    const [, pad, mark] = lines[i].match(ITEM), base = pad.length, ordered = /\d/.test(mark);
    const items = [];
    for (let m; i < lines.length && (m = lines[i].match(ITEM)) && /\d/.test(m[2]) === ordered;) {
      const wide = m[0].length - m[3].length, body = [m[3]];
      let fence = FENCE.test(m[3]) ? " ".repeat(wide) : null;
      for (i++; i < lines.length; i++) {
        const line = lines[i];
        if (fence !== null) {
          body.push(cut(line, fence));
          if (FENCE.test(line)) fence = null;
          continue;
        }
        const flat = line.replace(/^\s+/, w => w.replace(/\t/g, "    ")), by = lead(flat);
        if (flat.trim() && by < base + 2) break;
        body.push(flat.slice(Math.min(by, wide)));
        if (FENCE.test(line)) fence = line.slice(0, lead(line)).slice(0, wide);
      }
      const text = [];
      while (body.length && body[0].trim() && !SPECIAL.test(body[0])) text.push(inline(body.shift()));
      items.push(`<li>${text.join("<br>")}${blocks(body, depth + 1)}</li>`);
    }
    const start = ordered ? parseInt(mark, 10) : 1, tag = ordered ? "ol" : "ul";
    return [`<${tag}${start === 1 ? "" : ` start="${start}"`}>${items.join("")}</${tag}>`, i];
  }

  function blocks(lines, depth) {
    const out = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (FENCE.test(line)) {
        const body = [], pad = line.slice(0, lead(line));
        for (i++; i < lines.length && !FENCE.test(lines[i]); i++) body.push(cut(lines[i], pad));
        i++;
        out.push(`<pre class="code"><code>${esc(body.join("\n") + (body.length ? "\n" : ""))}</code></pre>`);
        continue;
      }
      const h = line.match(/^(#{1,6})\s+(.*)$/);
      if (h) { const n = Math.min(6, h[1].length + 3); out.push(`<h${n}>${inline(h[2])}</h${n}>`); i++; continue; }
      if (depth < DEEPEST && ITEM.test(line)) {
        const [html, next] = list(lines, i, depth);
        out.push(html); i = next;
        continue;
      }
      if (/^\s*>/.test(line)) {
        const q = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) q.push(inline(lines[i++].replace(/^\s*>\s?/, "")));
        out.push(`<blockquote>${q.join("<br>")}</blockquote>`);
        continue;
      }
      if (!line.trim()) { i++; continue; }
      const para = [];
      while (i < lines.length && lines[i].trim() && !SPECIAL.test(lines[i])) para.push(inline(lines[i++]));
      if (!para.length) para.push(inline(lines[i++]));
      out.push(`<p>${para.join("<br>")}</p>`);
    }
    return out.join("\n");
  }

  const renderMarkdown = src => blocks(String(src ?? "").replace(/[\u0000\u0001]/g, "").replace(/\r\n?/g, "\n").split("\n"), 0);

  if (typeof module !== "undefined" && module.exports) module.exports = {renderMarkdown};
  else root.renderMarkdown = renderMarkdown;
})(this);
