// Run with Node and playwright-core. Set CHROMIUM_PATH for a system browser.
// node tests/gomoku_browser.cjs [path/to/index.html] [screenshot-directory]
'use strict';
const assert = require('node:assert/strict');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { chromium } = require('playwright-core');

const target = pathToFileURL(process.argv[2] || path.join(__dirname, '../examples/gomoku/index.html')).href;
const output = process.argv[3];
const errors = [];

// Two-row stripes invert after every two rows, so neither diagonal can run five.
// In the second game two color swaps leave a single winning row, completed on move 225.
function fullBoard(win) {
  const black = [], white = [];
  for (let i=0; i<225; i++) {
    const isWhite = (i%15 + Math.floor(i/30)) % 2 === 1;
    const swap = win && [1, 3, 60, 64].includes(i);
    (isWhite !== swap ? white : black).push(i);
  }
  const last = win ? 2 : 223;
  black.splice(black.indexOf(last), 1);
  return [...black.flatMap((x,i) => [x,white[i]]), last];
}

async function open(browser, width, height, touch = false) {
  const page = await browser.newPage({viewport: {width, height}, hasTouch: touch, offline: true});
  page.setDefaultTimeout(5000);
  page.on('pageerror', e => errors.push(e.message));
  page.on('request', r => { if (r.url() !== target) errors.push(r.resourceType()); });
  await page.goto(target);
  assert.equal(await page.title(), '松间五子棋');
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  return page;
}

async function play(page, moves, touch = false) {
  const box = await page.locator('#board').boundingBox();
  assert.ok(box && Math.abs(box.width - box.height) < 1);
  for (const n of moves) {
    const x = box.x + (n % 15 + 0.5) * box.width / 15;
    const y = box.y + (Math.floor(n / 15) + 0.5) * box.height / 15;
    if (touch) await page.touchscreen.tap(x, y);
    else await page.mouse.click(x, y);
  }
}

async function check(page, count, turn) {
  assert.equal(await page.textContent('#count'), String(count));
  assert.equal(await page.locator('#stones circle').count(), count);
  assert.equal(await page.locator('#marks circle').count(), count ? 1 : 0);
  if (turn) assert.equal(await page.textContent('#turn'), turn);
}

async function capture(page, name) {
  if (output) await page.screenshot({path: path.join(output, name + '.png'), fullPage: true});
}

async function localGames(page) {
  await page.click('#local');
  await page.click('#restart');
  await play(page, [112, 112]);
  await check(page, 1, '白棋落子');
  assert.equal(await page.textContent('#last'), 'H8');
  await page.click('#undo');
  await check(page, 0, '黑棋落子');

  const game = [112, 113, 97, 127, 111, 96, 98, 126, 83, 67, 125, 109, 110, 82];
  await play(page, game);
  await check(page, game.length, '黑棋落子');
  await capture(page, 'desktop');

  for (const [stones, winner] of [
    [[0, 1, 2, 3, 4], '黑棋'], [[14, 29, 44, 59, 74], '白棋'],
    [[0, 16, 32, 48, 64], '白棋'], [[14, 28, 42, 56, 70], '黑棋'],
    [[0, 1, 2, 4, 5, 3], '黑棋']
  ]) {
    await page.click('#restart');
    const other = [210, 212, 214, 216, 218];
    const moves = stones.flatMap((s,i) => winner === '白棋' ? [other[i], s] : [s, other[i]]);
    if (winner === '黑棋') moves.pop();
    await play(page, moves);
    await check(page, moves.length, winner + '获胜');
    assert.equal(await page.locator('#marks line').count(), 1);
    await play(page, [112]);
    await check(page, moves.length, winner + '获胜');
    await page.click('#undo');
    await check(page, moves.length - 1, winner + '落子');
    assert.equal(await page.locator('#marks line').count(), 0);
    await play(page, [112]);
    await check(page, moves.length);
  }
  console.log('PASS local, duplicate clicks, four directions, overline, lock and undo');

  for (const win of [false, true]) {
    await page.click('#restart');
    const moves = fullBoard(win);
    assert.equal(new Set(moves).size, 225);
    // Dispatch real DOM clicks in one turn to avoid repainting all 225 positions per move.
    await page.evaluate(sequence => {
      const grid = document.querySelector('#board');
      const {left, top, width} = grid.getBoundingClientRect();
      for (const n of sequence) grid.dispatchEvent(new MouseEvent('click', {
        clientX: left + (n % 15 + 0.5) * width / 15,
        clientY: top + (Math.floor(n / 15) + 0.5) * width / 15
      }));
    }, moves);
    await check(page, 225, win ? '黑棋获胜' : '和局');
    await page.click('#undo');
    await check(page, 224, '黑棋落子');
  }
  console.log('PASS two 225-move games, draw and last-move win');
}

async function computerGames(page) {
  await check(page, 0, '黑棋落子');
  await play(page, [112, 0]);
  await check(page, 1, '电脑思考中');
  await page.waitForFunction(() => document.querySelector('#count').textContent === '2');
  await check(page, 2, '黑棋落子');
  await page.click('#undo');
  await check(page, 0);
  for (const action of ['undo', 'restart', 'local']) {
    await play(page, [112]);
    await page.click('#' + action);
    await page.waitForTimeout(650);
    await check(page, 0, '黑棋落子');
    assert.equal(await page.textContent('#last'), '—');
  }
  // Both sides threaten a win. The computer's decision must take its own win.
  await play(page, [0, 111, 1, 112, 2, 113, 3, 114, 120]);
  await check(page, 9, '白棋落子');
  assert.ok([110, 115].includes(await page.evaluate(() => chooseMove())));

  // Play only black. Verify the actual reply on the board for both types of forced block.
  await page.click('#computer');
  for (const [moves, block] of [
    [[112, 127, 111, 95, 110, 79], 63], // 79–95–111–127, closed at 143.
    [[128, 113, 173, 158], 143]        // 113–128–gap–158–173.
  ]) {
    await page.click('#restart');
    for (const move of moves) {
      await play(page, [move]);
      await page.waitForFunction(() => document.querySelector('#turn').textContent === '黑棋落子');
    }
    await check(page, moves.length * 2, '黑棋落子');
    const white = page.locator('#stones circle').last();
    assert.equal(await white.getAttribute('fill'), 'url(#white)');
    assert.equal(Number(await white.getAttribute('cx')), 20 + (block % 15) * 40);
    assert.equal(Number(await white.getAttribute('cy')), 20 + Math.floor(block / 15) * 40);
  }
  console.log('PASS AI reply, cancellation, blocking and win priority');

  // Play through both endings using the deterministic opponent.
  for (const [moves, outcome] of [
    [[0, 2, 4, 6, 8], '白棋获胜'],
    [[112, 98, 84, 100, 114, 113, 128, 143, 83], '黑棋获胜']
  ]) {
    await page.click('#restart');
    for (const move of moves) {
      await play(page, [move]);
      await page.waitForFunction(() => document.querySelector('#turn').textContent !== '电脑思考中');
    }
    const count = moves.length * 2 - Number(outcome === '黑棋获胜');
    await check(page, count, outcome);
    await play(page, [224]);
    await page.waitForTimeout(600);
    await check(page, count, outcome);
    await page.click('#undo');
    await check(page, (moves.length - 1) * 2, '黑棋落子');
  }
  console.log('PASS human win, computer win, terminal lock and paired undo');
}

async function run() {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_PATH, chromiumSandbox: true});
  try {
    const page = await open(browser, 1440, 900);
    await computerGames(page);
    await localGames(page);
    await page.click('#restart');
    await page.focus('#board');
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('Enter');
    await check(page, 1, '白棋落子');
    assert.equal(await page.textContent('#last'), 'I8');
    assert.equal(await page.locator('#cols span').count(), 15);
    assert.equal(await page.locator('#rows span').count(), 15);
    console.log('PASS keyboard navigation and coordinates');
    await page.close();
    for (const [w, h] of [[320, 640], [390, 844], [430, 932]]) {
      const phone = await open(browser, w, h, true);
      await phone.tap('#local');
      await play(phone, [0, 14, 210, 224, 112, 113], true);
      await check(phone, 6, '黑棋落子');
      assert.equal(await phone.textContent('#last'), 'I8');
      await phone.tap('#undo');
      await check(phone, 5, '白棋落子');
      await phone.tap('#restart');
      await check(phone, 0, '黑棋落子');
      if (w === 390) {
        await play(phone, [112, 111, 128, 98, 80, 97, 144, 129, 110, 113, 81, 127, 96], true);
        await check(phone, 13, '黑棋获胜');
        assert.equal(await phone.locator('#marks > :last-child').evaluate(n => n.tagName), 'circle');
        await capture(phone, 'mobile');
      }
      await phone.close();
    }
    assert.deepEqual(errors, []);
    console.log('PASS touch at 320, 390, 430, offline, no page errors');
  } finally {
    await browser.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
