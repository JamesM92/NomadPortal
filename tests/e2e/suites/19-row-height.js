// Micron rows stack flush: no empty line drawn for the newlines the converter
// puts between row <div>s, and no extra line-height in literal blocks. Also
// the wide-glyph pass, which wraps emoji, must not split surrogate pairs.
const T = 'dd'.repeat(16);
const rows = Array(10).fill('│ ███ ║');
const emoji = '🏠 Home 💬 Forum 📖 Kiwix ⚓ 🎮';
const html = '<div class="mu-page"><div id="t-lines">' +
  rows.map(r => `<div class="mu-line">${r}</div>`).join('\n') +
  '</div>\n<pre class="mu-literal" id="t-literal">' + rows.join('\n') +
  `</pre>\n<div class="mu-line" id="t-emoji">${emoji}</div></div>`;

module.exports = async ctx => {
  const p = await ctx.open({ poll: [{ micron: '>x', html }] });
  await p.evaluate(u => { navigateTo(u); }, `hash://${T}/page/index.mu`);
  await p.waitForFunction(() => document.querySelector('#t-literal'), null, { timeout: 4000 });
  const r = await p.evaluate(async () => {
    await document.fonts.ready;
    const $ = id => document.getElementById(id);
    const pitch = id => $(id).getBoundingClientRect().height / 10;
    return { line: pitch('t-lines'), literal: pitch('t-literal'),
             font: parseFloat(getComputedStyle($('t-literal')).fontSize),
             text: $('t-emoji').textContent,
             wrapped: [...$('t-emoji').querySelectorAll('.mu-wide-glyph')].map(e => e.textContent),
             split: [...$('t-emoji').querySelectorAll('.mu-wide-glyph')].filter(e => !e.textContent.isWellFormed()).length };
  });
  ctx.check(Math.abs(r.line - r.font) < 0.5, `ordinary rows stack flush (${r.line.toFixed(2)}px at ${r.font}px)`);
  ctx.check(Math.abs(r.literal - r.font) < 0.5, `literal-block rows stack flush (${r.literal.toFixed(2)}px at ${r.font}px)`);
  ctx.check(r.text === emoji, 'emoji text is unchanged by the wide-glyph pass');
  ctx.check(r.split === 0, `no emoji is split into surrogate halves (${r.wrapped.length} wrapped)`);
};
