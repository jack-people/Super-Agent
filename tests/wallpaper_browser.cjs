'use strict';
// Uses the isolated dashboard and browser created by tests/extensions_browser.py.
const assert = require('node:assert/strict');

module.exports = async function verifyWallpaper(page, shot) {
  const q = selector => page.locator(selector);
  const status = text => q('#wallpaper-status').filter({hasText:text}).waitFor();
  const image = selector => q(selector).evaluate(el => getComputedStyle(el).backgroundImage);
  const open = async () => {
    await q('#nav-settings').click();
    await q('#settings-search').fill('壁纸');
    await q('#settings-search').press('Enter');
    await q('#settings-search').clear();
    await q('#wallpaper-upload').waitFor();
  };
  await page.reload();
  await open();
  await shot('wallpaper-default');
  const writes = [];
  page.on('request', req => { if (req.method() === 'POST') writes.push(req.url()); });
  const fixture = await page.evaluate(() => {
    const canvas = document.createElement('canvas');
    canvas.width = 2880;
    canvas.height = 1620;
    const ctx = canvas.getContext('2d');
    const gradient = ctx.createLinearGradient(0, 0, canvas.width, canvas.height);
    gradient.addColorStop(0, '#2150d4');
    gradient.addColorStop(0.5, '#fda177');
    gradient.addColorStop(1, '#7051c2');
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#0f595b';
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.lineTo(2880, 1620);
    ctx.lineTo(0, 1620);
    ctx.fill();
    return canvas.toDataURL().split(',')[1];
  });
  const file = {name:'sample.png', mimeType:'image/png', buffer:Buffer.from(fixture, 'base64')};
  const [chooser] = await Promise.all([page.waitForEvent('filechooser'), q('#wallpaper-upload').click()]);
  await chooser.setFiles(file);
  await status('已保存');
  const preview = await image('#wallpaper-preview');
  assert.match(preview, /^url\("blob:/);
  for (const surface of ['.app-shell', '.navigation', '#settings', '#logs-panel', '#review']) {
    assert.ok((await image(surface)).includes(preview), surface);
  }
  assert.equal(await q('#workbench').evaluate(el => getComputedStyle(el).backgroundColor), 'rgba(0, 0, 0, 0)');
  const size = await q('#wallpaper-preview').evaluate(async el => {
    const img = new Image();
    img.src = getComputedStyle(el).backgroundImage.slice(5, -2);
    await img.decode();
    return [img.width, img.height];
  });
  assert.deepEqual(size, [2560, 1440]);
  await shot('wallpaper-light');
  await q('#wallpaper-file').setInputFiles({...file, buffer:Buffer.from('broken')});
  await status('无法读取这张图片');
  assert.equal(await image('#wallpaper-preview'), preview);
  await q('#wallpaper-group').evaluate((el, data) => {
    const transfer = new DataTransfer();
    const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
    transfer.items.add(new File([bytes], 'sample.png', {type:'image/png'}));
    el.dispatchEvent(new DragEvent('drop', {dataTransfer:transfer, bubbles:true}));
  }, fixture);
  await status('已保存');
  assert.notEqual(await image('#wallpaper-preview'), preview);
  await q('#wallpaper-fit').selectOption('contain');
  await q('#wallpaper-opacity').fill('65');
  await status('已保存');
  assert.equal(await q('#wallpaper-value').textContent(), '65%');
  await q('#scheme-dark').click();
  const blur = selector => q(selector).evaluate(el => getComputedStyle(el).backdropFilter);
  assert.match(await blur('.settings-sidebar'), /blur\(/);
  await q('#appearance-pane').evaluate(el => Promise.all(el.getAnimations({subtree:true}).map(a => a.finished)));
  await shot('wallpaper-dark');
  await q('#settings-close').click();
  assert.match(await blur('#sidebar'), /blur\(/);
  await shot('wallpaper-workbench');
  await q('#toggle-sidebar').click();
  assert.equal(await q('#sidebar').isVisible(), false);
  await q('#open-sidebar').click();
  await q('#sidebar-resize').press('ArrowRight');
  assert.equal(await q('#sidebar').evaluate(el => el.offsetWidth), 320);
  await q('#sidebar-resize').press('ArrowLeft');
  await q('#nav-logs').click();
  await q('#logs-panel[open]').waitFor();
  await shot('wallpaper-logs');
  await page.keyboard.press('Escape');
  await page.reload();
  await page.waitForSelector('html[data-wallpaper]');
  await q('#connection.connected').waitFor();
  await page.mouse.move(600, 100);
  await shot('wallpaper-light-sidebar');
  await page.setViewportSize({width:320, height:810});
  await q('#open-sidebar').click();
  assert.ok(await q('#sidebar').evaluate(el => el.scrollWidth <= el.clientWidth && el.clientWidth < innerWidth));
  await shot('wallpaper-drawer');
  await page.keyboard.press('Escape');
  assert.equal(await q('#sidebar').isVisible(), false);
  await page.setViewportSize({width:1440, height:925});
  await open();
  assert.equal(await q('#wallpaper-opacity').inputValue(), '65');
  assert.equal(await q('#wallpaper-fit').inputValue(), 'contain');
  assert.match(await q('#settings').evaluate(el => getComputedStyle(el).backgroundSize), /contain/);
  await q('#wallpaper-fit').selectOption('cover');
  await status('已保存');
  for (const width of [390, 320]) {
    await page.setViewportSize({width, height:810});
    await q('#wallpaper-opacity').scrollIntoViewIfNeeded();
    assert.ok(await q('#appearance-pane').evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await shot('wallpaper-' + width);
  }
  await q('#wallpaper-reset').click();
  await status('已恢复默认背景');
  assert.equal(await image('.app-shell'), 'none');
  assert.equal(await image('#settings'), 'none');
  assert.equal(await blur('#sidebar'), 'none');
  assert.equal(await blur('.settings-sidebar'), 'none');
  await page.setViewportSize({width:1440, height:925});
  await page.reload();
  await open();
  assert.equal(await q('#wallpaper-reset').isVisible(), false);
  assert.equal(await image('.app-shell'), 'none');

  // A blocked database must not prevent local display, replacement or removal.
  await page.addInitScript(() => Object.defineProperty(window, 'indexedDB', {
    get() { throw new DOMException('Storage disabled', 'SecurityError'); }
  }));
  await page.reload();
  await open();
  await status('无法读取本地背景');
  for (const mimeType of ['image/jpeg', 'image/webp']) {
    const buffer = Buffer.from(await page.evaluate(type => {
      const canvas = document.createElement('canvas');
      canvas.getContext('2d').fillRect(0, 0, 300, 150);
      return canvas.toDataURL(type).split(',')[1];
    }, mimeType), 'base64');
    const [choose] = await Promise.all([page.waitForEvent('filechooser'), q('#wallpaper-preview').click()]);
    await choose.setFiles({name:'sample.' + mimeType.split('/')[1], mimeType, buffer});
    await status('无法保存');
    assert.match(await image('.app-shell'), /blob:/);
  }
  await q('#wallpaper-reset').click();
  assert.equal(await image('.app-shell'), 'none');
  assert.deepEqual(writes, []);
  console.log('PASS Edge: global wallpaper, local upload/drop, invalid image, themes, resize, reload and reset');
};
