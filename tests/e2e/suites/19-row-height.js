// Micron rows stack flush: no empty line drawn for the newlines the converter
// puts between row <div>s, and no extra line-height in literal blocks. Also
// the wide-glyph pass, which wraps emoji, must not split surrogate pairs.
//
// The converter wraps a page in .mu-page only if it has a #!bg / #!fg header,
// so both shapes are checked.
const T = 'dd'.repeat(16);
const rows = Array(10).fill('│ ███ ║');
const emoji = '🏠 Home 💬 Forum 📖 Kiwix ⚓ 🎮';
const body = '<div class="mu-line">' + rows.join('</div>\n<div class="mu-line">') + '</div>\n' +
  '<pre class="mu-literal" id="t-literal">' + rows.join('\n') +
  `</pre>\n<div class="mu-line" id="t-emoji">${emoji}</div>`;
const shapes = {
  'with a #!bg header': `<div class="mu-page" style="background-color:#222222">${body}</div>`,
  'without a header': body,
};

module.exports = async ctx => {
  for (const [name, html] of Object.entries(shapes)) {
    const p = await ctx.open({ poll: [{ micron: '>x', html }] });
    await p.evaluate(u => { navigateTo(u); }, `hash://${T}/page/index.mu`);
    await p.waitForFunction(() => document.querySelector('#t-literal'), null, { timeout: 4000 });
    const r = await p.evaluate(async () => {
      await document.fonts.ready;
      const $ = id => document.getElementById(id);
      const lines = [...document.querySelectorAll('#page-content .mu-line:not(#t-emoji)')];
      const top = i => lines[i].getBoundingClientRect().top;
      return { line: (top(9) - top(0)) / 9, literal: $('t-literal').getBoundingClientRect().height / 10,
               font: parseFloat(getComputedStyle($('t-literal')).fontSize),
               text: $('t-emoji').textContent,
               split: [...$('t-emoji').querySelectorAll('.mu-wide-glyph')].filter(e => !e.textContent.isWellFormed()).length };
    });
    ctx.check(Math.abs(r.line - r.font) < 0.5, `${name}: ordinary rows stack flush (${r.line.toFixed(2)}px at ${r.font}px)`);
    ctx.check(Math.abs(r.literal - r.font) < 0.5, `${name}: literal-block rows stack flush (${r.literal.toFixed(2)}px at ${r.font}px)`);
    ctx.check(r.text === emoji, `${name}: emoji text is unchanged by the wide-glyph pass`);
    ctx.check(r.split === 0, `${name}: no emoji is split into surrogate halves`);
  }
};
